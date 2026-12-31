import cardsData from "./cards.json";

export const SUITS = ["C", "D", "H", "S"] as const;
export type Suit = (typeof SUITS)[number];

export const RANKS = [
  "2",
  "3",
  "4",
  "5",
  "6",
  "7",
  "8",
  "9",
  "10",
  "J",
  "Q",
  "K",
  "A",
] as const;
export type Rank = (typeof RANKS)[number];

export const CANONICAL_CARDS = [
  "2C", "3C", "4C", "5C", "6C", "7C", "8C", "9C", "10C", "JC", "QC", "KC", "AC",
  "2D", "3D", "4D", "5D", "6D", "7D", "8D", "9D", "10D", "JD", "QD", "KD", "AD",
  "2H", "3H", "4H", "5H", "6H", "7H", "8H", "9H", "10H", "JH", "QH", "KH", "AH",
  "2S", "3S", "4S", "5S", "6S", "7S", "8S", "9S", "10S", "JS", "QS", "KS", "AS",
] as const;

export type CanonicalCardCode = (typeof CANONICAL_CARDS)[number];

export const HIDDEN_CARD = "HIDDEN" as const;
export type HiddenCardCode = typeof HIDDEN_CARD;

export const ALL_CARD_CODES = [...CANONICAL_CARDS, HIDDEN_CARD] as const;
export type CardCodeOrHidden = (typeof ALL_CARD_CODES)[number];

export const SEAT_IDS = [
  "PLAYER_1",
  "PLAYER_2",
  "PLAYER_3",
  "PLAYER_4",
  "PLAYER_5",
  "PLAYER_6",
  "PLAYER_7",
] as const;
export type SeatId = (typeof SEAT_IDS)[number];

export const DEALER_ZONE = "DEALER" as const;
export const DISCARD_ZONE = "DISCARD" as const;

export const ZONE_IDS = [DEALER_ZONE, ...SEAT_IDS] as const;
export type ZoneId = (typeof ZONE_IDS)[number];

export const DETECTION_ZONE_IDS = [DEALER_ZONE, ...SEAT_IDS, DISCARD_ZONE] as const;
export type DetectionZoneId = (typeof DETECTION_ZONE_IDS)[number];

export const CANONICAL_CARD_SET: ReadonlySet<string> = new Set(CANONICAL_CARDS);
export const ALL_CARD_CODE_SET: ReadonlySet<string> = new Set(ALL_CARD_CODES);
export const SEAT_ID_SET: ReadonlySet<string> = new Set(SEAT_IDS);
export const ZONE_ID_SET: ReadonlySet<string> = new Set(ZONE_IDS);

export function isCanonicalCardCode(value: string): value is CanonicalCardCode {
  return CANONICAL_CARD_SET.has(value);
}

export function isCardCodeOrHidden(value: string): value is CardCodeOrHidden {
  return ALL_CARD_CODE_SET.has(value);
}

export function isSeatId(value: string): value is SeatId {
  return SEAT_ID_SET.has(value);
}

export function isZoneId(value: string): value is ZoneId {
  return ZONE_ID_SET.has(value);
}

export const SHARED_CARDS_META = cardsData;
