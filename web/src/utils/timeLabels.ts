export const names: Record<string, string> = {
  codex: "Codex",
  claude: "Claude",
  pi: "Pi",
  antigravity: "Antigravity",
  "antigravity-cli": "Antigravity CLI",
};

const MONTHS_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"] as const;

function pad2(n: number): string {
  return n < 10 ? "0" + n : String(n);
}

/** Exact Chromium parity with Intl.DateTimeFormat(loc, { month: "short", day: "numeric" }). */
export function formatMonthDay(d: Date, zh: boolean): string {
  return zh ? `${d.getMonth() + 1}月${d.getDate()}日` : `${MONTHS_EN[d.getMonth()]} ${d.getDate()}`;
}

/** Exact Chromium parity with Intl.DateTimeFormat(loc, { month: "short", day: "numeric", year: "numeric" }). */
export function formatMonthDayYear(d: Date, zh: boolean): string {
  return zh
    ? `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`
    : `${MONTHS_EN[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}`;
}

/** Exact Chromium parity with Intl.DateTimeFormat(loc, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }). */
export function formatMonthDayTime23(d: Date, zh: boolean): string {
  const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return zh ? `${d.getMonth() + 1}月${d.getDate()}日 ${hm}` : `${MONTHS_EN[d.getMonth()]} ${d.getDate()}, ${hm}`;
}

/** Exact Chromium parity with Intl.DateTimeFormat(loc, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }). */
export function formatClock23(d: Date): string {
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

/** Exact Chromium parity with Intl.DateTimeFormat("en-US"/"zh-CN", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }). */
export function formatEpochDotTimeFast(epochSec: number, zh: boolean): string {
  if (!epochSec || !Number.isFinite(epochSec)) return "";
  const d = new Date(epochSec * 1000);
  const h = d.getHours();
  const mm = pad2(d.getMinutes());
  if (zh) {
    return `${d.getMonth() + 1}月${d.getDate()}日 ${h}:${mm}`;
  }
  const h12 = h % 12 || 12;
  return `${MONTHS_EN[d.getMonth()]} ${d.getDate()}, ${h12}:${mm} ${h >= 12 ? "PM" : "AM"}`;
}

/** Exact parity with Intl.NumberFormat().format(Math.round(n)) without ICU loading. */
export function formatGroupedInt(n: number): string {
  const r = Math.round(n);
  if (r === 0) return "0";
  const neg = r < 0;
  const s = String(neg ? -r : r);
  if (s.length <= 3) return neg ? "-" + s : s;
  let out = "";
  let i = s.length;
  while (i > 3) {
    out = "," + s.slice(i - 3, i) + out;
    i -= 3;
  }
  out = s.slice(0, i) + out;
  return neg ? "-" + out : out;
}

/**
 * Exact parity with `Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(n)`
 * using decimal half-expand rounding on the shortest ECMA-262 decimal string (matches ICU/V8 for 2.675 -> 2.68, etc.).
 */
export function formatGroupedDec2(n: number): string {
  if (!Number.isFinite(n)) return String(n);
  const neg = n < 0 || Object.is(n, -0);
  const abs = Math.abs(n);
  if (abs === 0) return neg ? "-0.00" : "0.00";
  const s = String(abs);
  let digits: string;
  let exp: number;
  const eIdx = s.indexOf("e");
  if (eIdx >= 0) {
    const mant = s.slice(0, eIdx);
    exp = parseInt(s.slice(eIdx + 1), 10);
    const dot = mant.indexOf(".");
    if (dot >= 0) {
      digits = mant.slice(0, dot) + mant.slice(dot + 1);
      exp -= mant.length - dot - 1;
    } else {
      digits = mant;
    }
  } else {
    const dot = s.indexOf(".");
    if (dot >= 0) {
      digits = s.slice(0, dot) + s.slice(dot + 1);
      exp = -(s.length - dot - 1);
    } else {
      digits = s;
      exp = 0;
    }
  }
  const shift = exp + 2;
  let scaled: string;
  if (shift >= 0) {
    scaled = digits + "0".repeat(shift);
  } else {
    const drop = -shift;
    let kept: string;
    let roundUp = false;
    if (drop > digits.length) {
      kept = "0";
    } else if (drop === digits.length) {
      kept = "0";
      roundUp = digits.charCodeAt(0) >= 53;
    } else {
      const cut = digits.length - drop;
      kept = digits.slice(0, cut);
      roundUp = digits.charCodeAt(cut) >= 53;
    }
    if (roundUp) {
      const arr = kept.split("");
      let carry = 1;
      for (let i = arr.length - 1; i >= 0 && carry; i--) {
        const d = arr[i].charCodeAt(0) - 48 + carry;
        if (d === 10) {
          arr[i] = "0";
        } else {
          arr[i] = String(d);
          carry = 0;
        }
      }
      kept = (carry ? "1" : "") + arr.join("");
    }
    scaled = kept;
  }
  const padded = scaled.length <= 2 ? "0".repeat(3 - scaled.length) + scaled : scaled;
  const intPart = padded.slice(0, -2).replace(/^0+(?=\d)/, "");
  const fracPart = padded.slice(-2);
  let out = "";
  let i = intPart.length;
  while (i > 3) {
    out = "," + intPart.slice(i - 3, i) + out;
    i -= 3;
  }
  return (neg ? "-" : "") + intPart.slice(0, i) + out + "." + fracPart;
}

let cachedNowDayKey = "";
let cachedNowYear = 0;
let cachedNowAt = 0;

function getNowDateInfo() {
  const nowMs = Date.now();
  if (nowMs - cachedNowAt > 15_000 || !cachedNowDayKey) {
    const now = new Date(nowMs);
    cachedNowDayKey = now.toDateString();
    cachedNowYear = now.getFullYear();
    cachedNowAt = nowMs;
  }
  return { dayKey: cachedNowDayKey, year: cachedNowYear };
}

export function timeOf(value: string, seconds = false) {
  const date = new Date(value);
  if (Number.isNaN(+date)) return "—";
  return date.toTimeString().slice(0, seconds ? 8 : 5);
}

export function when(value: string, zh: boolean) {
  const date = new Date(value);
  if (Number.isNaN(+date)) return "—";
  const { dayKey, year } = getNowDateInfo();
  if (date.toDateString() === dayKey) return timeOf(value);
  return date.getFullYear() !== year
    ? formatMonthDayYear(date, zh)
    : formatMonthDay(date, zh);
}
