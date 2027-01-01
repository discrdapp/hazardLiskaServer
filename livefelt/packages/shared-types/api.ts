import type {
  CanonicalCardCode,
  CardCodeOrHidden,
  DetectionZoneId,
  SeatId,
  ZoneId,
} from "./cards";

export type FSMState =
  | "IDLE"
  | "WAITING_FOR_BETS"
  | "INITIAL_DEAL"
  | "INSURANCE_OFFER"
  | "PLAYER_TURN"
  | "DEALER_TURN"
  | "SETTLEMENT"
  | "ROUND_CLEANUP";

export type PlayerAction =
  | "HIT"
  | "STAND"
  | "DOUBLE"
  | "SPLIT"
  | "SURRENDER"
  | "INSURANCE_ACCEPT"
  | "INSURANCE_DECLINE"
  | "REVEAL_HOLE_CARD"
  | "NEXT_ROUND";

export type HandStatus =
  | "ACTIVE"
  | "STOOD"
  | "DOUBLED"
  | "BUSTED"
  | "SURRENDERED"
  | "BLACKJACK"
  | "SETTLED";

export type HandOutcome = "WIN" | "LOSS" | "PUSH" | "BLACKJACK" | "SURRENDER";

export type BlackjackPayout = "3:2" | "6:5";
export type DeckCount = 1 | 2 | 4 | 6 | 8;

export type TurnOrder = "LEFT_TO_RIGHT" | "RIGHT_TO_LEFT";
export type SideBetType = "PLAYER_PAIR" | "21_PLUS_3" | "BET_BEHIND";

export interface TableRules {
  deck_count: DeckCount;
  dealer_hits_soft_17: boolean;
  blackjack_payout: BlackjackPayout;
  allow_das: boolean;
  max_splits: number;
  allow_late_surrender: boolean;
  allow_insurance: boolean;
  penetration_threshold: number;
  min_bet: number;
  max_bet: number;
  active_seats: SeatId[];
  max_seats?: number;
  allow_multiple_seats?: boolean;
  allow_side_bets?: boolean;
  allow_bet_behind?: boolean;
  turn_order?: TurnOrder;
  decision_timer_seconds?: number;
  betting_timer_seconds?: number | null;
  host_override?: boolean;
}

export interface TableSeatInfo {
  seat_id: SeatId | string;
  occupant_user_id: string | null;
  display_name: string;
  is_local_guest: boolean;
  joined_at: string;
  auto_sit_out: boolean;
  chip_balance?: number | null;
  is_host?: boolean;
}

export interface SideBetView {
  id: string;
  seat_id: SeatId | string;
  owner_user_id: string | null;
  owner_display_name: string | null;
  bet_type: SideBetType;
  amount: number;
  status: "ACTIVE" | "SETTLED" | "WON" | "LOST" | "PUSH";
  outcome_label: string | null;
  multiplier: number | null;
  payout_amount: number;
  total_return: number;
}

export interface CardView {
  card_code: CardCodeOrHidden | string;
  position_index: number;
  is_hidden: boolean;
  source: string;
}

export interface ScoreView {
  best_total: number;
  hard_total: number;
  soft_total: number | null;
  is_soft: boolean;
  is_blackjack: boolean;
  is_bust: boolean;
}

export interface HandView {
  seat_id: SeatId | string;
  split_index: number;
  owner_user_id: string | null;
  bet_amount: number;
  insurance_amount: number;
  is_split_hand: boolean;
  is_split_aces: boolean;
  is_doubled: boolean;
  status: HandStatus;
  outcome: HandOutcome | null;
  payout_amount: number;
  total_return: number;
  insurance_payout_amount: number;
  insurance_return: number;
  score: ScoreView;
  cards: CardView[];
}

export interface SeatView {
  seat_id: SeatId | string;
  active: boolean;
  hands: HandView[];
}

export interface DealerView {
  hole_revealed: boolean;
  needs_card: boolean;
  score: ScoreView;
  cards: CardView[];
}

export interface ShoeView {
  id: string;
  deck_count: number;
  total_cards: number;
  cards_remaining: number;
  cards_dealt: number;
  penetration: number;
  penetration_threshold: number;
  needs_reshuffle: boolean;
  remaining_counts: Record<string, number>;
}

export interface RoundView {
  id: string;
  round_number: number;
  fsm_state: FSMState;
  dealer_hole_revealed: boolean;
  active_seat_index: number | null;
  active_hand_index: number | null;
  active_seat_id?: string | null;
  active_split_index?: number | null;
  bets_closed?: boolean;
  awaiting_hit?: boolean;
  decision_closes_at?: string | null;
  betting_closes_at?: string | null;
  deal_lanes?: [number, number][][];
  expected_initial_zone?: string | null;
  side_bets?: SideBetView[];
  legal_actions: PlayerAction[];
  dealer: DealerView;
  seats: SeatView[];
  started_at: string;
  settled_at: string | null;
}

export interface TableSummary {
  listed?: boolean;
  camera_live?: boolean;
  occupied?: string[];
  my_seats?: string[];
  id: string;
  name: string;
  owner_id: string;
  status: string;
  invite_code?: string | null;
  max_seats?: number;
  rules: TableRules;
  thresholds: Record<string, unknown>;
  created_at: string;
}

export interface TableDetail {
  id: string;
  name: string;
  owner_id: string;
  status: string;
  invite_code?: string | null;
  max_seats?: number;
  rules: TableRules;
  thresholds: Record<string, unknown>;
  shoe: ShoeView;
  current_round: RoundView | null;
  table_seats?: TableSeatInfo[];
  owner_chip_balance: number;
  viewer_user_id?: string | null;
  viewer_display_name?: string | null;
  viewer_chip_balance?: number | null;
  viewer_is_host?: boolean;
  created_at: string;
}

export interface UserProfile {
  id: string;
  display_name: string;
  role: string;
  email: string | null;
  chip_balance: number;
  created_at: string;
}

export interface HistoryHandItem {
  id: string;
  seat_id: string;
  split_index: number;
  bet_amount: number;
  insurance_amount: number;
  status: HandStatus | string;
  outcome: HandOutcome | string | null;
  payout_amount: number;
  best_total: number;
  is_soft: boolean;
  is_blackjack: boolean;
  cards: CardView[];
}

export interface HistoryRoundItem {
  id: string;
  round_number: number;
  shoe_id: string;
  fsm_state: FSMState | string;
  dealer_hole_revealed: boolean;
  started_at: string;
  settled_at: string | null;
  dealer_cards: CardView[];
  dealer_total: number;
  hands: HistoryHandItem[];
  removed_cards_count: number;
  net_delta?: number;
  ending_balance?: number | null;
}

export interface HistoryTelemetry {
  avg_inference_ms?: number | null;
  glare_events?: number;
  frames?: number;
  confused_pairs?: {predicted:string; actual:string; count:number}[];
  mode: "SIMULATOR_ONLY" | "MODEL_AVAILABLE" | string;
  total_detections?: number;
  auto_accepted_count?: number;
  approved_count?: number;
  overridden_count?: number;
  rejected_count?: number;
  auto_accept_rate: number | null;
  override_rate: number | null;
  avg_confidence: number | null;
  pending_reviews: number;
  avg_latency_ms?: number | null;
}

export interface TableHistoryResponse {
  table_id: string;
  page: number;
  page_size: number;
  total: number;
  items: HistoryRoundItem[];
  telemetry: HistoryTelemetry;
}

export interface ModelInfoResponse {
  mode: "SIMULATOR_ONLY" | "MODEL_AVAILABLE";
  model_path: string;
  weights_present: boolean;
  comparison_available?: boolean;
  enable_simulator: boolean;
  model_size_bytes: number | null;
  message: string;
}

export interface FaucetResetResponse {
  user_id: string;
  previous_balance: number;
  chip_balance: number;
}

export interface PendingVisionEvent {
  crop_url?: string | null;
  id: string;
  table_id: string;
  round_id: string | null;
  zone_id: DetectionZoneId | ZoneId | string;
  card_code: CardCodeOrHidden | string;
  confidence: number;
  bbox_norm: number[];
  source: string;
  status: string;
  reason: string;
  message: string;
  frame_seq: number;
  track_id: string;
  created_at: string;
}

export interface VisionEventReviewResponse {
  id: string;
  table_id: string;
  round_id: string | null;
  zone_id: string;
  card_code: string;
  confidence: number;
  status: string;
  applied_to_round: boolean;
}

export interface VisionDetectionPayload {
  eventId: string;
  cameraSessionId?: string;
  frameSeq?: number;
  trackId?: string;
  zoneId: DetectionZoneId;
  cardCode: CardCodeOrHidden;
  confidence: number;
  bboxNorm?: [number, number, number, number];
  isHidden?: boolean;
  source?: string;
  handIndex?: number | null;
}

export interface VisionOverlayPayload {
  progress?: number;
  event_id: string;
  frame_seq?: number;
  track_id?: string;
  zone_id?: string;
  card_code?: string;
  confidence?: number;
  bbox_norm?: number[];
  source?: string;
  disposition: string;
  reason: string;
  message?: string;
}

export interface PhoneStatusPayload {
  connected: boolean;
  mode: string;
  label: string;
  pairingId?: string;
  deviceLabel?: string;
  fps?: number;
  rttMs?: number | null;
  orientationDeg?: number;
  width?: number | null;
  height?: number | null;
  inferenceMs?: number | null;
  targetFps?: number;
  droppedFrames?: number;
  lastFrameSeq?: number;
  lastFrameAt?: number | null;
  glareZones?: Array<Record<string, unknown>>;
  blurScore?: number | null;
  paused?: boolean;
}

export interface PhoneFramePayload {
  mountShiftWarning?: boolean;
  warnings?: string[];
  modelAvailable?: boolean;
  frameSeq: number;
  width: number | null;
  height: number | null;
  orientationDeg: number;
  inferenceMs: number;
  targetFps: number;
  glareZones: Array<Record<string, unknown>>;
  blurScore: number | null;
  fps: number;
  rttMs: number | null;
  dataUrl: string;
}

export interface ZoneCalibration {
  zone_id: DetectionZoneId;
  polygon_norm: Array<[number, number]>;
  homography: number[][] | null;
  rotation_deg: 0 | 90 | 180 | 270;
  mirror_x: boolean;
  mirror_y: boolean;
}

export interface CalibrationResponse {
  table_id: string;
  zones: ZoneCalibration[];
  thresholds: Record<string, unknown>;
}

export interface CameraPairingCreateResponse {
  pairingId: string;
  pairingCode: string;
  pairingUrl: string;
  expiresAt: string;
}

export interface CameraPairingSummary {
  pairingId: string;
  tableId: string;
  pairingCode: string;
  status: string;
  deviceLabel: string | null;
  expiresAt: string;
  sessionExpiresAt: string | null;
  lastSeenAt: string | null;
  createdAt: string;
}

export interface CameraPairingActiveResponse {
  active: CameraPairingSummary | null;
  pending: CameraPairingSummary | null;
  phoneStatus: PhoneStatusPayload;
}

export interface CameraPairingClaimResponse {
  cameraSessionToken: string;
  tableId: string;
  pairingId: string;
  tableName: string;
  zones: ZoneCalibration[];
  thresholds: Record<string, unknown>;
  wsUrl: string;
  expiresAt: string;
  targetFps: number;
}

export interface CameraPairingRevokeResponse {
  pairingId: string;
  status: string;
  wsClosed: boolean;
}

export type WSServerEventType =
  | "TABLE_SNAPSHOT"
  | "STATE_UPDATED"
  | "VISION_OVERLAY"
  | "CARD_COMMITTED"
  | "RECONCILIATION_REQUIRED"
  | "PHONE_STATUS"
  | "PHONE_FRAME"
  | "ERROR"
  | "PONG";

export interface WSServerEnvelope<T = Record<string, unknown>> {
  type: WSServerEventType;
  seq: number;
  ts: number;
  payload: T;
}

export type WSClientEventType =
  | "PING"
  | "REQUEST_SNAPSHOT"
  | "SIMULATE_DETECTION"
  | "PLAYER_ACTION";

export interface WSClientEnvelope<T = Record<string, unknown>> {
  type: WSClientEventType;
  payload: T;
}

export interface SimulateDetectionResult {
  cardCode: CanonicalCardCode | "HIDDEN";
  zoneId: DetectionZoneId;
  confidence: number;
}
