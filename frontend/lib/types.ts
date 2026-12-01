/**
 * Wire types, mirroring the API's DTOs.
 *
 * Hand-written rather than generated so the console depends on a small,
 * readable contract. `Money` is the important one: the API sends integer minor
 * units plus a pre-formatted display string, and the client never does
 * arithmetic on a float.
 */

export interface Money {
  minor: number;
  currency: string;
  major: string;
  display: string;
}

export interface Page<T> {
  items: T[];
  count: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface ApiErrorBody {
  code: string;
  message: string;
  details: Record<string, unknown>;
  correlation_id: string | null;
}

export type Role =
  | "owner"
  | "admin"
  | "controller"
  | "ap_manager"
  | "ap_clerk"
  | "approver"
  | "auditor"
  | "viewer";

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
}

export interface WhoAmI {
  id: string;
  tenant_id: string;
  kind: string;
  role: Role;
  email: string | null;
  display_name: string;
  scopes: string[];
  approval_limit_minor: number | null;
  api_key_id: string | null;
  is_service: boolean;
}

export interface UserOut {
  id: string;
  tenant_id: string;
  email: string;
  display_name: string;
  role: Role;
  is_active: boolean;
  /** Minor units. Null means the role's default applies. */
  approval_limit: number | null;
  last_login_at: string | null;
  created_at: string;
}

export interface ApiKeyOut {
  id: string;
  name: string;
  prefix: string;
  role: Role;
  granted_scopes: string[];
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface MintedApiKey {
  id: string;
  name: string;
  prefix: string;
  /** Returned exactly once. Only a hash is stored server-side. */
  secret: string;
}

export type InvoiceStatus =
  | "received"
  | "extracting"
  | "needs_review"
  | "matching"
  | "exception"
  | "pending_approval"
  | "approved"
  | "scheduled"
  | "paid"
  | "rejected"
  | "void";

export interface InvoiceSummary {
  id: string;
  status: InvoiceStatus;
  vendor_id: string | null;
  vendor_name: string;
  invoice_number: string;
  po_number: string | null;
  total: Money | null;
  invoice_date: string | null;
  due_date: string | null;
  gl_code: string | null;
  risk_flags: string[];
  /** Three-way match exception codes, so a queue row can explain itself. */
  match_exceptions: string[];
  decision_reason: string;
  source: string;
  received_at: string;
  updated_at: string;
}

export interface ExtractedField {
  field: string;
  value: string;
  confidence: number;
  source: string;
}

export interface Extraction {
  model: string;
  overall_confidence: number;
  needs_review_reasons: string[];
  fields: ExtractedField[];
}

export interface InvoiceLine {
  line_no: number;
  description: string;
  quantity: number;
  unit_price: Money | null;
  amount: Money | null;
  gl_code: string | null;
  po_line_no: number | null;
  sku: string | null;
  tax: Money | null;
}

/**
 * The shape the match engine serialises into `match_summary`.
 *
 * The keys are `invoice_line` / `po_line`, not the `_no` suffix the DTOs use
 * elsewhere: this JSON is persisted on the invoice row, so the stored shape is
 * the contract. Renaming it server-side would blank the match table for every
 * invoice already in the database.
 */
export interface MatchLine {
  invoice_line: number;
  po_line: number | null;
  status: string;
  exceptions: string[];
  detail: string;
}

export interface MatchSummary {
  match_type?: string;
  status?: string;
  exceptions?: string[];
  explanation?: string;
  po_id?: string | null;
  receipt_id?: string | null;
  lines?: MatchLine[];
}

export interface InvoiceDetail extends InvoiceSummary {
  tenant_id: string;
  currency: string;
  subtotal: Money | null;
  tax: Money | null;
  lines: InvoiceLine[];
  extraction: Extraction | null;
  match_summary: MatchSummary;
  created_by: string | null;
  coded_by: string | null;
  approved_by: string[];
  rejected_reason: string | null;
  source_reference: string | null;
  content_hash: string;
  paid_at: string | null;
  version: number;
  document_text: string;
}

export interface Decision {
  outcome: string;
  reasons: string[];
  approval_id: string | null;
  risk_flags: string[];
  policy: Record<string, unknown>;
  match_summary: MatchSummary;
  extraction_confidence: number;
}

export interface IngestResponse {
  invoice: InvoiceDetail;
  created: boolean;
  duplicate_of: string | null;
  decision: Decision | null;
}

export interface ProcessResponse {
  invoice: InvoiceDetail;
  decision: Decision | null;
}

export interface ApprovalAction {
  actor_id: string;
  decision: string;
  at: string;
  note: string;
}

export interface Approval {
  id: string;
  tenant_id: string;
  invoice_id: string;
  amount: Money;
  required_role: Role;
  reason: string;
  status: string;
  assigned_to: string | null;
  forbidden_approver_ids: string[];
  actions: ApprovalAction[];
  created_at: string;
  decided_at: string | null;
  decided_by: string | null;
  version: number;
  can_i_approve: boolean | null;
  blocked_reason: string | null;
}

export interface BankRef {
  last4: string;
  currency: string;
  country: string;
  fingerprint: string;
  updated_at: string;
}

export interface BankChange {
  at: string;
  old_last4: string | null;
  new_last4: string;
  changed_by: string;
  verified: boolean;
  verified_by: string | null;
}

export interface Vendor {
  id: string;
  tenant_id: string;
  name: string;
  normalized_name: string;
  status: string;
  risk: string;
  email: string | null;
  default_currency: string;
  default_gl_code: string | null;
  payment_terms_days: number;
  early_pay_discount_pct: number;
  early_pay_discount_days: number;
  payable: boolean;
  recently_changed_bank: boolean;
  bank: BankRef | null;
  bank_change_history: BankChange[];
  created_at: string;
  updated_at: string;
  version: number;
}

export interface RevealedBank {
  vendor_id: string;
  /** Null when the vendor has no details on file. This read is audited. */
  details: string | null;
}

export interface PurchaseOrderLine {
  line_no: number;
  description: string;
  sku: string | null;
  quantity: number;
  unit_price: Money;
  amount: Money;
  gl_code: string | null;
  billed_quantity: number;
  received_quantity: number;
  open_quantity: number;
}

export interface PurchaseOrder {
  id: string;
  tenant_id: string;
  po_number: string;
  vendor_id: string;
  currency: string;
  status: string;
  requires_receipt: boolean;
  total: Money;
  buyer_id: string | null;
  ordered_date: string | null;
  created_at: string;
  version: number;
  lines: PurchaseOrderLine[];
}

export interface ReceiptLine {
  po_line_no: number;
  quantity_received: number;
  received_date: string;
}

export interface GoodsReceipt {
  id: string;
  tenant_id: string;
  receipt_number: string;
  po_id: string;
  received_by: string | null;
  created_at: string;
  lines: ReceiptLine[];
}

export interface Payment {
  id: string;
  tenant_id: string;
  invoice_id: string;
  vendor_id: string;
  amount: Money;
  method: string;
  status: string;
  scheduled_date: string | null;
  discount_captured: Money | null;
  external_reference: string | null;
  failure_reason: string | null;
  run_id: string | null;
  created_at: string;
  settled_at: string | null;
  version: number;
}

export interface ScheduleResponse {
  payment: Payment;
  created: boolean;
  discount_captured: Money | null;
}

export interface Dashboard {
  currency: string;
  invoice_counts: Record<string, number>;
  open_payable_minor: number;
  scheduled_minor: number;
  overdue_count: number;
  exceptions_count: number;
  pending_approvals: number;
  touchless_rate: number;
  jobs: Record<string, number>;
  top_gl: Array<{ gl_code?: string | null; amount_minor?: number; count?: number }>;
  cash_forecast: Array<{ bucket?: string; amount_minor?: number }>;
}

export interface AuditEvent {
  id: string;
  actor_id: string | null;
  actor_kind: string | null;
  action: string;
  resource_type: string | null;
  resource_id: string | null;
  correlation_id: string | null;
  summary: string;
  detail: Record<string, unknown>;
  created_at: string | null;
}

export interface ProposedAction {
  action: string;
  arguments: Record<string, unknown>;
  description: string;
  confirm_token: string;
}

export interface AgentResponse {
  run_id: string;
  answer: string;
  intent: string | null;
  tool_calls: Array<Record<string, unknown>>;
  requires_confirmation: boolean;
  proposed_action: ProposedAction | null;
  data: unknown;
}

export interface AgentTool {
  name: string;
  description: string;
  sensitive: boolean;
  parameters: Record<string, unknown>;
}

export interface IntegrationStatus {
  kind: string;
  configured: boolean;
  signing_secret_set: boolean;
  mode: string;
}

export interface VerifyIntegrationResponse {
  kind: string;
  ok: boolean;
  status_code: number | null;
  detail: string;
  sandbox: boolean;
}

export interface TickResponse {
  claimed: number;
  succeeded: number;
  failed: number;
  reclaimed: number;
  did_work: boolean;
}

export interface Readiness {
  status: string;
  database: string;
  ai_provider: string;
  integration_mode: string;
  problems: string[];
}
