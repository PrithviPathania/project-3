# project-3

Phase 3 adds Supabase sign-in and caches the diet data and dashboard calculations in Azure Blob Storage.

## Azure deployment

Publish the `backend` directory to the project's Python Function App. Set `AzureWebJobsStorage` to the storage account containing `diets/All_Diets.csv` so the blob trigger and API use the same source. Set `SUPABASE_URL` to the frontend's Supabase project URL. If the project still uses HS256 access tokens, set `SUPABASE_JWT_SECRET` as a Function App secret. Allow the Static Web App origin in Function App CORS, and confirm the deployed dashboard URL is allowed in Supabase's redirect settings.

The Flex Consumption app uses an Event Grid-based blob trigger. Configure a `Microsoft.Storage.BlobCreated` subscription for the exact subject `/blobServices/default/containers/diets/blobs/All_Diets.csv` and send it to the blob extension webhook for `refresh_diets_cache`. [Azure setup guide](https://learn.microsoft.com/en-us/azure/azure-functions/functions-debug-event-grid-trigger-local)

Each snapshot contains cleaned recipes and the nutrition and clustering results. It lives under `diets/phase3-cache/v1/` and is keyed by the source blob's ETag. The API checks the current ETag and reuses the snapshot across requests and workers. If a request arrives before the trigger finishes, the same Blob Storage lease coordinates the build.

## Phase 3 video

1. Use a demo storage account with two versions of `All_Diets.csv`. Give the second version a change visible in the dashboard, such as adding a recipe to one diet.
2. Upload the first version, open the dashboard, and show the recipe count. Upload the second version and show the new cache blob and the Function App log entry beginning with `Published cleaned diets and visualization results`. Reload the visualizations and show the updated result without another build for that ETag.
3. Demonstrate email/password registration and sign-in, sign in with at least one OAuth provider, then show the display name and logout. Explain how Supabase stores the user metadata and handles password hashing and encryption at rest using the project's configuration as evidence.
4. Demonstrate the diet filter, keyword search, and pagination with a result set that spans multiple pages.

Supabase documents how it stores the registration name as user metadata, salts and hashes passwords with bcrypt, and encrypts hosted customer data at rest with AES-256. [User metadata](https://supabase.com/docs/guides/auth/managing-user-data) · [Password storage](https://supabase.com/docs/guides/auth/password-security) · [Encryption at rest](https://supabase.com/security)
