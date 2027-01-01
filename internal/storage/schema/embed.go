package schema

import _ "embed"

//go:embed core_v1.sql
var CoreV1 string

//go:embed runtime_v1.sql
var RuntimeV1 string

//go:embed runtime_telegram.sql
var RuntimeTelegram string

//go:embed runtime_gap_receipts.sql
var RuntimeGapReceipts string

//go:embed runtime_job_history.sql
var RuntimeJobHistory string

//go:embed history_catalog.sql
var HistoryCatalog string

//go:embed history_hold.sql
var HistoryHold string

//go:embed airing.sql
var Airing string

//go:embed inventory.sql
var Inventory string

//go:embed asset_delivery_receipt.sql
var AssetDeliveryReceipt string

//go:embed runtime_resource_sources.sql
var RuntimeResourceSources string

//go:embed runtime_console_notice.sql
var RuntimeConsoleNotice string

//go:embed asset_authority.sql
var AssetAuthority string

//go:embed runtime_manual_review.sql
var RuntimeManualReview string

//go:embed player_subscriptions.sql
var PlayerSubscriptions string

//go:embed asset_restore.sql
var AssetRestore string

//go:embed version_candidate.sql
var VersionCandidate string
