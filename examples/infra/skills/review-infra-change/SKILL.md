---
name: review-infra-change
description: Review the synthetic change plan and reconcile the local mock receipt.
---

1. Read the two operations in the uploaded plan. Confirm the new service, its monthly cost in credits, and the service marked for removal.
2. When the cost prompt appears, confirm that it matches the uploaded plan. For removal, type the service name from the plan exactly.
3. After a decline or cancellation, check that the mock ledger still shows its original service and has no charge or receipt for this plan.
4. After completion, download the receipt. Check the file size and SHA-256 against the download metadata, then compare both CSV rows with the approved plan.
