import azure.functions as func
from azure.core import MatchConditions
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob import BlobServiceClient
from functools import lru_cache
from hashlib import sha256
import logging
import pandas as pd
import io
import json
import os
import time
import jwt
from jwt import PyJWKClient

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

# Supabase JWT verification (PyJWT)
# The frontend sends "Authorization: Bearer <Supabase access token>".
# Asymmetric tokens (ES256/RS256) are verified against Supabase's public JWKS;
# legacy HS256 tokens are verified with SUPABASE_JWT_SECRET if it is configured.
_jwks_client = None


def _supabase_url() -> str:
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("SUPABASE_URL is not configured in Azure Function App environment variables.")
    return url


def _get_jwks_client() -> PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        # Public signing keys are cached in memory for an hour, so verification is local and fast
        _jwks_client = PyJWKClient(
            f"{_supabase_url()}/auth/v1/.well-known/jwks.json",
            cache_keys=True,
            lifespan=3600,
        )
    return _jwks_client


def _json_error(message: str, status_code: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"status": "error", "error": message}),
        status_code=status_code,
        mimetype="application/json",
    )


def _require_auth(req: func.HttpRequest):
    """Return (claims, None) for a valid Supabase JWT, or (None, HttpResponse) to send back."""
    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, _json_error("Unauthorized: missing Bearer token.", 401)

    token = auth_header[7:].strip()
    try:
        issuer = f"{_supabase_url()}/auth/v1"
        alg = jwt.get_unverified_header(token).get("alg", "")

        if alg == "HS256":
            jwt_secret = os.environ.get("SUPABASE_JWT_SECRET")
            if not jwt_secret:
                raise RuntimeError("SUPABASE_JWT_SECRET is required to verify HS256 tokens.")
            claims = jwt.decode(
                token, jwt_secret, algorithms=["HS256"], audience="authenticated", issuer=issuer
            )
        else:
            signing_key = _get_jwks_client().get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, signing_key.key, algorithms=["ES256", "RS256"], audience="authenticated", issuer=issuer
            )
        return claims, None
    except jwt.PyJWTError as exc:
        return None, _json_error(f"Unauthorized: {exc}", 401)
    except Exception as exc:
        return None, _json_error(f"Auth configuration error: {exc}", 500)


SOURCE_BLOB = "All_Diets.csv"
CACHE_PREFIX = "phase3-cache/v1"


@lru_cache(maxsize=1)
def _diet_container():
    connection_string = os.environ.get("AzureWebJobsStorage") or os.environ.get("STORAGE_CONNECTION_STRING")
    if not connection_string:
        raise RuntimeError("Storage connection string not configured in Azure environment variables.")
    return BlobServiceClient.from_connection_string(connection_string).get_container_client("diets")


def _clean_diets(blob_data: bytes) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(blob_data))
    for col in ["Protein(g)", "Carbs(g)", "Fat(g)"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["Diet_type", "Protein(g)", "Carbs(g)", "Fat(g)"])

    return df


def _calculate_nutrition(df: pd.DataFrame) -> dict:
    avg_macros = (
        df.groupby("Diet_type")[["Protein(g)", "Carbs(g)", "Fat(g)"]]
        .mean()
        .round(2)
        .reset_index()
    )

    top_protein = (
        df.sort_values("Protein(g)", ascending=False)
        .groupby("Diet_type")
        .head(5)[["Diet_type", "Recipe_name", "Cuisine_type", "Protein(g)"]]
    )

    highest_protein_diet = (
        None if avg_macros.empty else avg_macros.set_index("Diet_type")["Protein(g)"].idxmax()
    )

    common_cuisines = (
        df.dropna(subset=["Cuisine_type"]).groupby("Diet_type")["Cuisine_type"]
        .agg(lambda x: x.value_counts().idxmax())
        .to_dict()
    )

    diet_distribution = df["Diet_type"].value_counts().to_dict()

    return {
        "status": "success",
        "message": "Successfully retrieved and processed nutrition data from Azure Blob Storage.",
        "total_recipes_processed": len(df),
        "highest_protein_diet": highest_protein_diet,
        "average_macronutrients": avg_macros.to_dict(orient="records"),
        "top_protein_recipes": json.loads(top_protein.to_json(orient="records", double_precision=15)),
        "common_cuisines": common_cuisines,
        "diet_distribution": diet_distribution,
    }


@app.route(route="recipes")
def get_recipes(req: func.HttpRequest) -> func.HttpResponse:
    _, auth_error = _require_auth(req)
    if auth_error:
        return auth_error

    start_time = time.time()

    try:
        snapshot = _current_snapshot()
        df = snapshot["recipes"]
        all_diet_types = snapshot["diet_types"]

        # 2. Optional filters: diet_type (exact match, case-insensitive) and search (substring match on recipe name)
        diet_type = req.params.get("diet_type")
        search = req.params.get("search")

        if diet_type and diet_type.lower() != "all":
            df = df[df["Diet_type"].str.lower() == diet_type.lower()]

        if search:
            df = df[df["Recipe_name"].str.contains(search, case=False, na=False, regex=False)]

        # 3. Pagination parameters, with safe fallbacks for missing/invalid input
        try:
            page = max(1, int(req.params.get("page", 1)))
        except (TypeError, ValueError):
            page = 1

        try:
            page_size = min(100, max(1, int(req.params.get("page_size", 10))))
        except (TypeError, ValueError):
            page_size = 10

        total_records = len(df)
        total_pages = max(1, -(-total_records // page_size))  # ceiling division
        page = min(page, total_pages)

        start_index = (page - 1) * page_size
        end_index = start_index + page_size
        page_df = df.iloc[start_index:end_index]

        recipes = json.loads(page_df.to_json(orient="records", double_precision=15))

        execution_time = round(time.time() - start_time, 3)

        payload = {
            "status": "success",
            "execution_time_seconds": execution_time,
            "total_records": total_records,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "diet_types": all_diet_types,
            "recipes": recipes
        }

        return func.HttpResponse(
            json.dumps(payload),
            status_code=200,
            mimetype="application/json"
        )

    except Exception as e:
        return func.HttpResponse(
            json.dumps({
                "status": "error",
                "error": str(e),
                "execution_time_seconds": round(time.time() - start_time, 3)
            }),
            status_code=500,
            mimetype="application/json"
        )


def _calculate_clusters(df: pd.DataFrame) -> dict:
    df = df.copy()
    # 2. Convert macronutrient grams to calories (Protein: 4 kcal/g, Carbs: 4 kcal/g, Fat: 9 kcal/g)
    protein_cal = df["Protein(g)"] * 4
    carbs_cal = df["Carbs(g)"] * 4
    fat_cal = df["Fat(g)"] * 9
    total_cal = (protein_cal + carbs_cal + fat_cal).replace(0, 1)  # avoid division by zero

    # 3. Calculate percentage of total calories contributed by each macronutrient
    p_pct = protein_cal / total_cal
    c_pct = carbs_cal / total_cal
    f_pct = fat_cal / total_cal

    # 4. Classify recipes into 4 intuitive clusters using calorie-based rules:
    #    - High-Protein: Protein contributes 40%+ of calories and dominates
    #    - High-Carb: Carbs contribute 45%+ of calories and dominate
    #    - High-Fat: Fat contributes 45%+ of calories and dominates
    #    - Balanced Nutrition: No single macronutrient dominates
    cluster = pd.Series("Balanced Nutrition", index=df.index)
    cluster[(p_pct >= 0.40) & (p_pct > c_pct) & (p_pct > f_pct)] = "High-Protein"
    cluster[(c_pct >= 0.45) & (c_pct > p_pct) & (c_pct > f_pct)] = "High-Carb"
    cluster[(f_pct >= 0.45) & (f_pct > p_pct) & (f_pct > c_pct)] = "High-Fat"
    df["Cluster"] = cluster
    df["p_pct"] = p_pct
    df["c_pct"] = c_pct
    df["f_pct"] = f_pct

    # 5. Metadata description and visual theme for each cluster
    cluster_info = {
        "High-Protein": {
            "description": "Recipes where protein contributes 40% or more of total calories. Supports muscle repair, recovery, and satiety.",
            "color": "#2563eb",
            "sample_label": "Highest in Protein"
        },
        "High-Carb": {
            "description": "Recipes where carbohydrates contribute 45% or more of total calories. Energy-rich, grain and plant-forward meals.",
            "color": "#16a34a",
            "sample_label": "Highest in Carbs"
        },
        "High-Fat": {
            "description": "Recipes where fat contributes 45% or more of total calories. Found across multiple diet types including Keto, Paleo, and Mediterranean.",
            "color": "#d97706",
            "sample_label": "Highest in Fat"
        },
        "Balanced Nutrition": {
            "description": "Recipes with no single dominant macronutrient. Everyday meals with moderate protein, carbs, and fat.",
            "color": "#7c3aed",
            "sample_label": "Most Balanced"
        }
    }

    # 6. Aggregate summary metrics for each cluster
    clusters_result = []
    for name, info in cluster_info.items():
        # Filter DataFrame (df) to keep only recipes belonging to the current cluster
        grp = df[df["Cluster"] == name]
        if len(grp) == 0:
            continue

        # Select the 5 most representative recipes for each cluster
        if name == "High-Protein":
            samples = grp.sort_values("p_pct", ascending=False)["Recipe_name"].head(5).tolist()
        elif name == "High-Carb":
            samples = grp.sort_values("c_pct", ascending=False)["Recipe_name"].head(5).tolist()
        elif name == "High-Fat":
            samples = grp.sort_values("f_pct", ascending=False)["Recipe_name"].head(5).tolist()
        else:  # Balanced Nutrition: recipes closest to an even 33.3% split across all 3 macros
            balance_diff = (grp["p_pct"] - 1/3).abs() + (grp["c_pct"] - 1/3).abs() + (grp["f_pct"] - 1/3).abs()
            samples = grp.loc[balance_diff.nsmallest(5).index, "Recipe_name"].tolist()

        clusters_result.append({
            "cluster_name": name,
            "description": info["description"],
            "color": info["color"],
            "sample_label": info["sample_label"],
            "recipe_count": len(grp),
            "percentage_of_total": round((len(grp) / len(df)) * 100, 1),
            "avg_macros": {
                "Protein(g)": round(grp["Protein(g)"].mean(), 1),
                "Carbs(g)": round(grp["Carbs(g)"].mean(), 1),
                "Fat(g)": round(grp["Fat(g)"].mean(), 1)
            },
            "dominant_diets": grp["Diet_type"].value_counts().head(5).to_dict(),
            "sample_recipes": samples
        })

    return {
        "status": "success",
        "total_recipes_analyzed": len(df),
        "total_clusters": len(clusters_result),
        "clusters": clusters_result,
    }


@lru_cache(maxsize=1)
def _snapshot_for_version(etag: str) -> dict:
    container = _diet_container()
    source = container.get_blob_client(SOURCE_BLOB)
    version_key = sha256(etag.encode()).hexdigest()
    cache = container.get_blob_client(f"{CACHE_PREFIX}/{version_key}.json")
    try:
        if cached := cache.download_blob().readall():
            return _decode_snapshot(cached)
    except ResourceNotFoundError:
        try:
            cache.upload_blob(b"")
        except ResourceExistsError:
            pass  # Another worker created the cache entry.

    # The lease serializes builds across HTTP requests, trigger retries and Function workers.
    deadline = time.monotonic() + 65
    while True:
        try:
            lease = cache.acquire_lease(lease_duration=60)
            break
        except HttpResponseError as exc:
            if exc.error_code != "LeaseAlreadyPresent" or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
            if cached := cache.download_blob().readall():
                return _decode_snapshot(cached)

    try:
        # Another worker may have published the snapshot before we acquired the lease.
        if cached := cache.download_blob().readall():
            return _decode_snapshot(cached)

        contents = source.download_blob(etag=etag, match_condition=MatchConditions.IfNotModified).readall()
        df = _clean_diets(contents)
        recipe_columns = ["Diet_type", "Recipe_name", "Cuisine_type", "Protein(g)", "Carbs(g)", "Fat(g)"]
        snapshot = {
            "recipes": json.loads(df[recipe_columns].to_json(orient="split", index=False, double_precision=15)),
            "diet_types": sorted(df["Diet_type"].str.lower().unique().tolist()),
            "nutrition": _calculate_nutrition(df),
            "clusters": _calculate_clusters(df),
        }
        lease.renew()
        cache.upload_blob(json.dumps(snapshot).encode(), overwrite=True, lease=lease)
        logging.info("Published cleaned diets and visualization results for CSV ETag %s", etag)
        return _decode_snapshot(snapshot)
    finally:
        try:
            lease.release()
        except HttpResponseError:
            logging.warning("Unable to release the diets cache lease", exc_info=True)


def _decode_snapshot(snapshot: bytes | dict) -> dict:
    if isinstance(snapshot, bytes):
        snapshot = json.loads(snapshot)
    recipes = snapshot["recipes"]
    snapshot["recipes"] = pd.DataFrame(recipes["data"], columns=recipes["columns"]).astype(
        {"Diet_type": "string", "Recipe_name": "string"}
    )
    return snapshot


def _current_snapshot() -> dict:
    source = _diet_container().get_blob_client(SOURCE_BLOB)
    for attempt in range(3):
        try:
            return _snapshot_for_version(source.get_blob_properties().etag)
        except ResourceModifiedError:
            if attempt == 2:
                raise


@app.blob_trigger(
    arg_name="source_blob",
    path=f"diets/{SOURCE_BLOB}",
    connection="AzureWebJobsStorage",
    source="EventGrid",
)
def refresh_diets_cache(source_blob: func.InputStream) -> None:
    _current_snapshot()


def _serve_visualization(req: func.HttpRequest, key: str) -> func.HttpResponse:
    _, auth_error = _require_auth(req)
    if auth_error:
        return auth_error

    start_time = time.perf_counter()
    try:
        payload = _current_snapshot()[key]
    except Exception:
        logging.exception("Unable to load cached %s results", key)
        return _json_error("Unable to load visualization results.", 500)

    return func.HttpResponse(
        json.dumps({**payload, "execution_time_seconds": round(time.perf_counter() - start_time, 3)}),
        mimetype="application/json",
    )


@app.route(route="nutrition")
def get_nutrition_insights(req: func.HttpRequest) -> func.HttpResponse:
    return _serve_visualization(req, "nutrition")


@app.route(route="clusters")
def get_clusters(req: func.HttpRequest) -> func.HttpResponse:
    return _serve_visualization(req, "clusters")
