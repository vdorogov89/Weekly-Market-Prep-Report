"""
Monthly trading journal statistics -> Telegram bot.

This is a SEPARATE script/workflow from the others in this repo — sends
its own message, on its own schedule, to the same Telegram bot.

What this does:
1. Downloads your trading journal as CSV from a Google Sheet (published
   via a plain "anyone with the link can view" share, exported as CSV —
   no Google API key or OAuth needed, see README for setup).
2. Filters rows to trades CLOSED in the previous calendar month (by
   Close_Date — that's when a trade's result is realized).
3. Computes win rate and average R broken down by: overall, instrument,
   day of week, rule-based vs discretionary, CFTC-consensus-aligned vs
   not, setup tag, and holding period (intraday / swing / position).
4. Sends a Russian-language summary to Telegram — no AI involved, this
   is plain arithmetic on your own data.

Expected Google Sheet columns (header row, in this order or any order —
matched by name, not position):
    Open_Date | Close_Date | Instrument | Direction | Open_Price | Close_Price | Result_R | Rule_Based | CFTC_Aligned | State | Setup | Notes | Open_Time | Close_Time | Stop_Price | Target_Price | Exit_Reason | CFTC_Level
    Optional extra columns: Result_USD (profit without swap) | Swap | Carry (За/Против/Нейтр., FX pairs) | Hold_Hours | MAE_R | MFE_R (MAE/MFE in R, filled by mae_mfe.py)

    (The last six are optional and can simply be appended after Notes.)

    Open_Date     - date you entered the trade, YYYY-MM-DD (or common formats)
    Close_Date    - date you closed the trade, same format. Required —
                    this is what "last month" filtering uses, and it's
                    also what makes a specific trade findable later when
                    you ask about it (Claude can locate it by date/price
                    instead of having to guess which trade you mean).
    Instrument    - e.g. EURUSD, XAUUSD (free text)
    Direction     - Long / Short (for reference, not used in stats)
    Open_Price    - price you entered at (optional but recommended — lets
                    a specific trade be cross-checked against real price
                    history later, e.g. via the weekly range/levels report)
    Close_Price   - price you exited at (same as above, optional)
    Result_R      - numeric: your result in R-multiples (or % — just be
                    consistent). Positive = win, negative = loss, 0 = BE.
    Rule_Based    - Да / Нет (was this a planned, system trade)
    CFTC_Aligned  - by FLOW: Да / Нет / Не проверял. Compare your direction
                    with the side where large speculators ADDED more
                    contracts over the latest week (the "Изменение
                    контрактов за неделю" line of the weekly CFTC report:
                    whichever of Long/Short grew more). Use the latest
                    report published BEFORE your entry.
    CFTC_Level    - by LEVEL: Да / Нет / Не проверял. Compare your direction
                    with the side holding the majority of positions (the
                    "Long X% / Short Y%" line of the same report). The two
                    can disagree — e.g. 90% long (level) while that week's
                    new contracts were mostly short (flow) — and the
                    report breaks results down by each, plus the combos,
                    so you can see which one actually carries information.
                    Fill both the same way every time.
    State         - your state at entry, one word: Усталость / Спокойствие /
                    Азарт (optional; blank is fine — such trades are simply
                    left out of the by-state breakdown)
    Setup         - free-text tag (breakout, reversal, news, etc.)
    Notes         - free text, not used in stats
    Open_Time /   - HH:MM, in one consistent timezone (e.g. your terminal's).
    Close_Time      Optional. Used only to find a trade again later and to
                    catch typos (close time earlier than open time).
    Stop_Price    - your planned stop at entry. Optional, but this is what
                    lets the report compare planned risk/reward with what
                    you actually got, and check that R matches the prices.
    Target_Price  - your planned target at entry. Optional.
    Exit_Reason   - Стоп / Тейк / Вручную / По времени (optional): why the
                    trade actually ended.

Data checks: every run also validates the rows it reads (close before open,
R sign contradicting the price move, stop/target on the wrong side of entry,
R not matching the prices when a stop is given, unparseable rows) and lists
problems at the top of the Telegram message so typos get fixed instead of
silently skewing the stats.

Requirements (installed automatically by the GitHub Actions workflow):
    pip install requests

Environment variables required:
    TELEGRAM_BOT_TOKEN     - same one already used by the other scripts
    TELEGRAM_CHAT_ID       - same one already used by the other scripts
    JOURNAL_SHEET_CSV_URL  - the CSV export URL of your Google Sheet
                             (see README for how to get this)

NOTE: unlike the other scripts in this repo, this one needs no state
file — each run freshly computes stats for "last calendar month" from
whatever is in the sheet at run time, so there's nothing to persist
between runs.
"""

import csv
import io
import os
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
SHEET_CSV_URL = os.environ.get("JOURNAL_SHEET_CSV_URL")

# Filled by fetch_journal_rows(): open positions (no Close_Date) that have a Swap value.
OPEN_POSITIONS = []

MIN_SAMPLES_FOR_BREAKDOWN = 3  # don't report a bucket's stats on fewer trades than this

DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%m/%d/%Y", "%d/%m/%Y")


# ---------------------------------------------------------------------
# Fetching + parsing the sheet
# ---------------------------------------------------------------------

def fetch_journal_rows() -> tuple:
    """
    Returns (rows, skipped) where rows are parsed trades and skipped is a
    list of human-readable strings for rows that couldn't be used at all
    (so they're reported instead of vanishing silently).
    """
    if not SHEET_CSV_URL:
        raise RuntimeError("JOURNAL_SHEET_CSV_URL is not set.")

    resp = requests.get(SHEET_CSV_URL, timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    reader = csv.DictReader(io.StringIO(resp.text))
    rows = []
    skipped = []
    OPEN_POSITIONS.clear()
    for raw in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        label = f"{row.get('Open_Date') or '?'} {row.get('Instrument') or '?'}"

        if not row.get("Close_Date"):
            # Completely empty rows are normal in a sheet; a row with data
            # but no Close_Date is worth mentioning.
            # A row with no Close_Date AND no Result_R is simply a trade that
            # is still open (rows are created at entry, see State logging) —
            # normal, not an error. Only a filled Result_R without a
            # Close_Date is a real mistake worth flagging.
            if row.get("Result_R"):
                skipped.append(f"{label}: строка пропущена — есть Result_R, но не заполнен Close_Date")
            elif row.get("Instrument") and _parse_float(row.get("Swap", "")) is not None and row.get("Open_Date"):
                od = _parse_date(row["Open_Date"])
                if od is not None:
                    OPEN_POSITIONS.append({"instrument": row["Instrument"], "open_date": od,
                                           "swap": _parse_float(row.get("Swap", ""))})
            continue
        close_date = _parse_date(row["Close_Date"])
        if close_date is None:
            skipped.append(f"{label}: строка пропущена — не читается Close_Date {row['Close_Date']!r}")
            continue

        open_date = _parse_date(row["Open_Date"]) if row.get("Open_Date") else None

        result_r = _parse_float(row.get("Result_R", ""))
        if result_r is None and not row.get("Result_R") and _parse_float(row.get("Result_USD", "")) is not None:
            # Closed trade recorded only in dollars (stop unknown, so no R): kept in the
            # sheet for the record, left out of the R-based statistics without a warning.
            continue
        if result_r is None:
            skipped.append(f"{close_date.strftime('%d.%m.%Y')} {row.get('Instrument') or '?'}: строка пропущена — не читается Result_R {row.get('Result_R', '')!r}")
            continue

        open_price = _parse_float(row.get("Open_Price", ""))
        close_price = _parse_float(row.get("Close_Price", ""))
        stop_price = _parse_float(row.get("Stop_Price", ""))
        target_price = _parse_float(row.get("Target_Price", ""))
        direction_norm = normalize_direction(row.get("Direction", ""))
        open_time = _parse_time(row.get("Open_Time", ""))
        close_time = _parse_time(row.get("Close_Time", ""))

        holding_days = (close_date - open_date).days if open_date else None
        holding_hours, hours_exact = compute_holding_hours(open_date, open_time, close_date, close_time)

        trade = {
            "open_date": open_date,
            "close_date": close_date,
            "open_time": open_time,
            "close_time": close_time,
            "instrument": row.get("Instrument", "").strip() or "?",
            "direction": row.get("Direction", "").strip(),
            "direction_norm": direction_norm,
            "open_price": open_price,
            "close_price": close_price,
            "stop_price": stop_price,
            "target_price": target_price,
            "exit_reason": normalize_exit_reason(row.get("Exit_Reason", "")),
            "result_r": result_r,
            "rule_based": row.get("Rule_Based", "").strip().lower(),
            "cftc_aligned": row.get("CFTC_Aligned", "").strip().lower(),
            "cftc_level": row.get("CFTC_Level", "").strip().lower(),
            "carry": row.get("Carry", "").strip().lower(),
            "result_usd": _parse_float(row.get("Result_USD", "")),
            "swap": _parse_float(row.get("Swap", "")),
            "mae_r": _parse_float(row.get("MAE_R", "")),
            "mfe_r": _parse_float(row.get("MFE_R", "")),
            "h_to_05r": _parse_float(row.get("Hours_to_05R", "")),
            "notes": row.get("Notes", ""),
            "state": normalize_state(row.get("State", "")),
            "setup": row.get("Setup", "").strip() or "(без тега)",
            "holding_days": holding_days,
            "holding_hours": holding_hours,
            "hours_exact": hours_exact,
        }
        trade["planned_rr"] = planned_rr(trade)
        trade["issues"] = validate_trade(trade)
        rows.append(trade)
    return rows, skipped


def normalize_direction(text: str) -> str:
    """Returns "long", "short" or "" (unknown/empty)."""
    t = (text or "").strip().lower()
    if t.startswith(("long", "лонг", "buy", "покуп")):
        return "long"
    if t.startswith(("short", "шорт", "sell", "прод")):
        return "short"
    return ""


def normalize_exit_reason(text: str) -> str:
    t = (text or "").strip().lower()
    if not t:
        return ""
    if t.startswith(("стоп", "stop", "sl")):
        return "Стоп"
    if t.startswith(("тейк", "цел", "tp", "take", "target")):
        return "Тейк"
    if t.startswith(("вруч", "дискр", "manual")):
        return "Вручную"
    if t.startswith(("врем", "time")):
        return "По времени"
    return t.capitalize()


def _signed_move(t: dict):
    """Price move in the trade's favour (+) or against (-), or None."""
    if t["direction_norm"] and t["open_price"] is not None and t["close_price"] is not None:
        raw = t["close_price"] - t["open_price"]
        return raw if t["direction_norm"] == "long" else -raw
    return None


def planned_rr(t: dict):
    """Planned reward:risk from stop/target/entry, or None if not computable."""
    o, st, tg, d = t["open_price"], t["stop_price"], t["target_price"], t["direction_norm"]
    if None in (o, st, tg) or not d:
        return None
    risk = abs(o - st)
    if risk == 0:
        return None
    # Both must be on the correct sides of entry, otherwise it's a typo
    # (reported by validate_trade) and a planned R:R would be meaningless.
    if d == "long" and not (st < o < tg):
        return None
    if d == "short" and not (tg < o < st):
        return None
    return abs(tg - o) / risk


def validate_trade(t: dict) -> list:
    """Returns a list of short Russian problem descriptions (empty = fine)."""
    problems = []

    if t["open_date"] is not None:
        if t["close_date"] < t["open_date"]:
            problems.append("дата закрытия раньше даты открытия (опечатка в годе?)")
        elif (t["close_date"] - t["open_date"]).days > 365:
            problems.append("сделка длится больше года (опечатка в дате?)")
        elif (
            t["close_date"] == t["open_date"]
            and t["open_time"] is not None
            and t["close_time"] is not None
            and t["close_time"] < t["open_time"]
        ):
            problems.append("время закрытия раньше времени открытия")

    move = _signed_move(t)
    if move is not None and move != 0 and abs(t["result_r"]) >= 0.05:
        if (move > 0) != (t["result_r"] > 0):
            problems.append("знак Result_R не совпадает с движением цены (направление/цены/R перепутаны?)")

    o, st, tg, d = t["open_price"], t["stop_price"], t["target_price"], t["direction_norm"]
    if o is not None and d:
        if st is not None and ((d == "long" and st >= o) or (d == "short" and st <= o)):
            problems.append("стоп стоит не с той стороны от цены входа")
        if tg is not None and ((d == "long" and tg <= o) or (d == "short" and tg >= o)):
            problems.append("цель стоит не с той стороны от цены входа")

    if move is not None and st is not None and o is not None and abs(o - st) > 0:
        correct_side = (d == "long" and st < o) or (d == "short" and st > o)
        if correct_side:
            implied_r = move / abs(o - st)
            if abs(implied_r - t["result_r"]) > 0.3:
                problems.append(f"R по ценам ≈ {implied_r:+.2f}, а в таблице {t['result_r']:+.2f}")

    return problems


def normalize_state(text: str) -> str:
    """
    Maps free-typed state text to one of three canonical labels, tolerating
    case and common endings (Усталость / устал / усталый -> Усталость).
    Returns "" if empty. Unrecognized non-empty text is kept as typed
    (capitalized), so a custom state you invent still gets its own bucket.
    """
    t = (text or "").strip().lower()
    if not t:
        return ""
    if t.startswith("устал"):
        return "Усталость"
    if t.startswith("спок"):
        return "Спокойствие"
    if t.startswith("азарт"):
        return "Азарт"
    return t.capitalize()


def _parse_date(text: str):
    text = (text or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_time(text: str):
    text = (text or "").strip()
    if not text:
        return None
    for fmt in ("%H:%M", "%H.%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def _parse_float(text: str):
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------

def previous_month_bounds(today: date) -> tuple:
    first_of_this_month = today.replace(day=1)
    last_of_prev_month = first_of_this_month - timedelta(days=1)
    first_of_prev_month = last_of_prev_month.replace(day=1)
    return first_of_prev_month, last_of_prev_month


def _bucket_stats(trades: list) -> dict:
    n = len(trades)
    wins = sum(1 for t in trades if t["result_r"] > 0)
    total_r = sum(t["result_r"] for t in trades)
    avg_r = total_r / n if n else 0.0
    win_rate = 100 * wins / n if n else 0.0
    return {"n": n, "wins": wins, "win_rate": win_rate, "total_r": total_r, "avg_r": avg_r}


def compute_breakdown(trades: list, key_func) -> dict:
    groups = defaultdict(list)
    for t in trades:
        groups[key_func(t)].append(t)
    return {k: _bucket_stats(v) for k, v in groups.items() if v}


RUSSIAN_WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]


SHORT_MAX_HOURS = 24      # short:  up to 24 hours
MEDIUM_MAX_HOURS = 120    # medium: 1-5 days; long: more than 5 days
HOLD_LABELS = ("Короткие (до 24 ч)", "Средние (1-5 дн.)", "Длинные (более 5 дн.)")
MIN_PER_SIDE_FOR_RULE = 3  # wins AND losses needed for the winners-vs-losers rule


def compute_holding_hours(open_date, open_time, close_date, close_time):
    """Returns (hours, exact). Exact only when both dates AND both times are
    filled; otherwise the whole-day difference x 24 is used (exact=False)."""
    if open_date is None or close_date is None:
        return None, False
    if open_time is not None and close_time is not None:
        start = datetime.combine(open_date, open_time)
        end = datetime.combine(close_date, close_time)
        return (end - start).total_seconds() / 3600, True
    return (close_date - open_date).days * 24.0, False


def holding_bucket(hours: float) -> str:
    if hours <= SHORT_MAX_HOURS:
        return HOLD_LABELS[0]
    if hours <= MEDIUM_MAX_HOURS:
        return HOLD_LABELS[1]
    return HOLD_LABELS[2]


def fmt_hours(hours: float) -> str:
    if hours < 48:
        return f"{hours:.0f} ч" if hours >= 1 else f"{hours * 60:.0f} мин"
    return f"{hours / 24:.1f} дн."


def _median(values: list) -> float:
    v = sorted(values)
    n = len(v)
    mid = n // 2
    return v[mid] if n % 2 else (v[mid - 1] + v[mid]) / 2


def duration_section(trades: list) -> list:
    """Lines for the duration block: groups, winners-vs-losers and a rule
    that is only stated when there is enough data behind it."""
    usable = [t for t in trades if t.get("holding_hours") is not None and t["holding_hours"] >= 0]
    if not usable:
        return []
    lines = ["\u23F1 По длительности сделки:"]
    by_duration = compute_breakdown(usable, lambda t: holding_bucket(t["holding_hours"]))
    for label in HOLD_LABELS:
        if label in by_duration:
            lines.append(fmt_bucket(label, by_duration[label]))
    if any(not t["hours_exact"] for t in usable):
        lines.append("  (где не заполнено Open_Time/Close_Time, длительность округлена до суток)")

    wins = [t["holding_hours"] for t in usable if t["result_r"] > 0]
    stop_losses = [t["holding_hours"] for t in usable if t["result_r"] < 0 and t["exit_reason"] == "Стоп"]
    other_losses = [t["holding_hours"] for t in usable if t["result_r"] < 0 and t["exit_reason"] != "Стоп"]
    lines.append("")
    if len(wins) >= MIN_PER_SIDE_FOR_RULE and (stop_losses or other_losses):
        mw = _median(wins)
        parts = [f"прибыльные {fmt_hours(mw)}"]
        if stop_losses:
            parts.append(f"убыточные по стопу {fmt_hours(_median(stop_losses))} ({len(stop_losses)})")
        if other_losses:
            parts.append(f"убыточные закрытые не по стопу {fmt_hours(_median(other_losses))} ({len(other_losses)})")
        lines.append("  Медиана удержания: " + ", ".join(parts))
        if len(other_losses) >= MIN_PER_SIDE_FOR_RULE and _median(other_losses) > 1.5 * mw:
            limit = mw * 1.5
            lines.append(
                f"  Правило: убыточные сделки, закрытые не по стопу, держатся заметно дольше прибыльных. "
                f"Если сделка живёт дольше {fmt_hours(limit)} и не в плюсе, "
                f"решение закрыть или оставить принимайте по плану, а не по надежде."
            )
        elif stop_losses and not other_losses:
            lines.append(
                "  Убытки закрывались по заранее выставленному стопу: долгое удержание тут плановое, "
                "а не «по надежде». Нарушением было бы двигать стоп."
            )
        elif other_losses and _median(other_losses) * 1.5 < mw:
            lines.append(
                "  Убытки вы режете быстро, а прибыль держите дольше: это здоровая картина. "
                "Проверьте только, не закрываете ли прибыльные раньше цели."
            )
        else:
            lines.append("  Длительность прибыльных и убыточных, закрытых не по стопу, близка или данных мало: "
                         "правила по времени выхода из этих данных не видно.")
    else:
        n_loss = len(stop_losses) + len(other_losses)
        lines.append(
            f"  Правило по времени выхода пока не формируется: нужно хотя бы {MIN_PER_SIDE_FOR_RULE} прибыльных "
            f"и убыточные сделки (сейчас {len(wins)} и {n_loss})."
        )
    lines.append("")
    return lines


# ---------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------

MIN_FOR_MAE_MFE = 3


def money_section(trades: list) -> list:
    """Dollar result block from the optional Result_USD column (profit WITHOUT
    swap) and the optional Swap column. Silent when Result_USD is empty."""
    usable = [t for t in trades if t.get("result_usd") is not None]
    if not usable:
        return []

    def money(v):
        return f"{v:+,.2f} $".replace(",", " ")

    total = sum(t["result_usd"] for t in usable)
    swap = sum(t["swap"] for t in usable if t.get("swap") is not None)
    wins = [t["result_usd"] for t in usable if t["result_usd"] > 0]
    losses = [t["result_usd"] for t in usable if t["result_usd"] < 0]
    lines = ["\U0001F4B5 Результат в долларах (без свопа):",
             f"  Итого: {money(total)} по {len(usable)} сделкам",
             f"  Своп по этим сделкам: {money(swap)}, с учётом свопа: {money(total + swap)}"]
    if wins:
        lines.append(f"  Средний выигрыш: {money(sum(wins) / len(wins))} ({len(wins)} шт.)")
    if losses:
        lines.append(f"  Средний проигрыш: {money(sum(losses) / len(losses))} ({len(losses)} шт.)")
    if wins and losses:
        lines.append(f"  Профит-фактор: {sum(wins) / -sum(losses):.2f} (выигрыши / проигрыши)")
        best = max(usable, key=lambda t: t["result_usd"])
        worst = min(usable, key=lambda t: t["result_usd"])
        lines.append(f"  Лучшая: {best['instrument']} {money(best['result_usd'])}, "
                     f"худшая: {worst['instrument']} {money(worst['result_usd'])}")
    lines.append("")
    return lines


def mae_mfe_section(trades: list) -> list:
    """MAE/MFE block from the optional MAE_R / MFE_R columns (filled by
    mae_mfe.py from exact MT5 bars). Silent when the columns are empty."""
    usable = [t for t in trades if t.get("mae_r") is not None and t.get("mfe_r") is not None]
    if not usable:
        return []
    lines = ["\U0001F4D0 MAE/MFE (ход цены внутри сделки, в R):"]
    if len(usable) < MIN_FOR_MAE_MFE:
        lines.append(f"  Данных пока мало ({len(usable)} сделок с MAE_R/MFE_R, нужно хотя бы {MIN_FOR_MAE_MFE}).")
        lines.append("")
        return lines

    winners = [t for t in usable if t["result_r"] > 0]
    losers = [t for t in usable if t["result_r"] < 0]
    if losers:
        avg_mfe = sum(t["mfe_r"] for t in losers) / len(losers)
        big = sum(1 for t in losers if t["mfe_r"] >= 1.0)
        lines.append(f"  Убыточные ({len(losers)}): до разворота в среднем успевали показать {avg_mfe:+.2f}R, "
                     f"{big} из них доходили до +1R и выше.")
        if len(losers) >= MIN_FOR_MAE_MFE and avg_mfe >= 0.5:
            lines.append("  → Убытки часто были в плюсе: подумайте о частичной фиксации или переносе стопа в безубыток.")
    if winners:
        avg_mae = sum(t["mae_r"] for t in winners) / len(winners)
        close_calls = sum(1 for t in winners if t["mae_r"] >= 0.8)
        caps = [t["result_r"] / t["mfe_r"] for t in winners if t["mfe_r"] > 0]
        cap_text = f", в среднем забрано {100 * sum(caps) / len(caps):.0f}% лучшего хода" if caps else ""
        lines.append(f"  Прибыльные ({len(winners)}): просадка до плюса в среднем {avg_mae:.2f}R, "
                     f"{close_calls} почти выбивали стоп (0.8R и больше){cap_text}.")
        if len(winners) >= MIN_FOR_MAE_MFE and caps and sum(caps) / len(caps) < 0.5:
            lines.append("  → Прибыльные закрываются рано: из хода забирается меньше половины.")
    lines.append("")
    return lines


MIN_FOR_TIME_STOP = 5


def time_to_progress_section(trades: list) -> list:
    """How fast trades first reached +0.5R (optional Hours_to_05R column,
    filled by mae_mfe.py). Basis for a time-stop: if winners usually show
    +0.5R within N hours and losers never do, "no progress after N hours"
    is a usable exit rule. Silent until there is enough data."""
    closed = [t for t in trades if t.get("mfe_r") is not None and t.get("result_r") is not None]
    if len(closed) < MIN_FOR_TIME_STOP:
        return []
    winners = [t for t in closed if t["result_r"] > 0]
    losers = [t for t in closed if t["result_r"] < 0]
    fast = sorted(t["h_to_05r"] for t in winners if t.get("h_to_05r") is not None)
    lines = ["\u23F1 Тайм-стоп (за сколько часов сделка впервые даёт +0.5R):"]
    if fast:
        med = fast[len(fast) // 2]
        lines.append(f"  Прибыльные ({len(fast)} с данными): +0.5R за {med:.0f} ч (медиана), "
                     f"самая долгая {fast[-1]:.0f} ч.")
    never = sum(1 for t in losers if t["mfe_r"] < 0.5)
    if losers:
        lines.append(f"  Убыточные ({len(losers)}): {never} так и не дошли до +0.5R.")
    if fast and losers and len(fast) >= MIN_FOR_TIME_STOP and never / len(losers) >= 0.7:
        limit = fast[-1] * 1.25
        lines.append(f"  → Кандидат в правило: нет +0.5R за ~{limit:.0f} ч — закрыть или сократить половину "
                     f"(проверять на малом риске).")
    elif len(fast) < MIN_FOR_TIME_STOP:
        lines.append(f"  Данных пока мало ({len(fast)} прибыльных с временем, нужно {MIN_FOR_TIME_STOP}).")
    lines.append("")
    return lines


def carry_section(trades: list) -> list:
    """Results by carry side of FX pairs (За / Против / Нейтр.), from the
    optional Carry column. Silent when the column is empty."""
    def label(t):
        c = t.get("carry", "")
        if c.startswith("за"):
            return "По carry"
        if c.startswith("против"):
            return "Против carry"
        if c.startswith("нейтр"):
            return "Нейтрально"
        return None
    usable = [t for t in trades if label(t)]
    if not usable:
        return []
    lines = ["\U0001F4B1 Carry (разница ставок, только валютные пары):"]
    by_carry = compute_breakdown(usable, label)
    for key in ("По carry", "Против carry", "Нейтрально"):
        if key in by_carry:
            lines.append(fmt_bucket(key, by_carry[key]))
    lines.append("  (у вашего брокера сторона «по carry» не оплачивается: своп там около нуля)")
    lines.append("")
    return lines


def open_positions_section(today: date) -> list:
    """Accrued swap on still-open positions and a rough weekly run-rate."""
    items = [p for p in OPEN_POSITIONS if p.get("swap") is not None]
    if not items:
        return []
    total = sum(p["swap"] for p in items)
    lines = ["\U0001F4B8 Стоимость удержания открытых позиций (по колонке Swap):"]
    weekly_total = 0.0
    for p in sorted(items, key=lambda x: x["swap"]):
        days = max((today - p["open_date"]).days, 1)
        weekly = p["swap"] / days * 7
        weekly_total += weekly
        lines.append(f"  {p['instrument']} с {p['open_date'].strftime('%d.%m')}: {p['swap']:+.2f} $ "
                     f"(≈ {weekly:+.2f} $ в неделю)")
    lines.append(f"  Итого накоплено: {total:+.2f} $, в среднем ≈ {weekly_total:+.2f} $ в неделю.")
    lines.append("  Оценка по среднему темпу: через среду тройной своп, поэтому недели неравны.")
    lines.append("")
    return lines


def fmt_bucket(label: str, stats: dict) -> str:
    if stats["n"] < MIN_SAMPLES_FOR_BREAKDOWN:
        return f"  {label}: недостаточно данных ({stats['n']} сделок)"
    sign = "+" if stats["total_r"] >= 0 else ""
    return (
        f"  {label}: {stats['n']} сделок, винрейт {stats['win_rate']:.0f}%, "
        f"сумма {sign}{stats['total_r']:.1f}R, среднее {stats['avg_r']:+.2f}R"
    )


MAX_ISSUES_SHOWN = 10


EQUITY_WINDOW = 20      # trades in the moving average
EQUITY_MIN_WINDOW = 5   # shorter window used until there are enough trades


def equity_curve_section(all_trades: list) -> list:
    """Information only (no risk rule attached): where the equity curve in R
    stands relative to its moving average over the last N closed trades.
    Uses every closed trade with an R value, in close-date order."""
    ordered = sorted((t for t in all_trades if t.get("result_r") is not None),
                     key=lambda t: (t["close_date"], t.get("close_time") or 0))
    n = len(ordered)
    if n < EQUITY_MIN_WINDOW + 1:
        return []
    window = EQUITY_WINDOW if n > EQUITY_WINDOW else EQUITY_MIN_WINDOW
    curve = [0.0]
    for t in ordered:
        curve.append(curve[-1] + t["result_r"])
    ma = sum(curve[-window:]) / window
    now = curve[-1]
    peak = max(curve)
    side = "выше" if now >= ma else "ниже"
    lines = ["\U0001F4C8 Кривая капитала (в R, информация, не правило):",
             f"  Всего {n} сделок с R: {now:+.2f}R, пик {peak:+.2f}R, от пика {now - peak:+.2f}R.",
             f"  Скользящая средняя за {window} точек: {ma:+.2f}R, кривая {side} неё на {abs(now - ma):.2f}R."]
    if window != EQUITY_WINDOW:
        lines.append(f"  (окно {EQUITY_WINDOW} включится, когда сделок станет больше {EQUITY_WINDOW}; пока короче.)")
    lines.append("")
    return lines


MIN_ALL_TIME = 10  # all-time block appears once the journal has this many trades with R


def all_time_section(all_trades: list) -> list:
    """Same breakdowns as the monthly ones but over every closed trade with R.
    Only groups with enough trades are shown; the monthly numbers above are unchanged."""
    ts = [t for t in all_trades if t.get("result_r") is not None]
    if len(ts) < MIN_ALL_TIME:
        return []
    ov = _bucket_stats(ts)
    lines = [f"\U0001F4DA За всё время ({ov['n']} сделок с R): итого {ov['total_r']:+.1f}R, "
             f"винрейт {ov['win_rate']:.0f}%, среднее {ov['avg_r']:+.2f}R"]

    def block(title, key_func, order=None, trades=None):
        groups = compute_breakdown(trades if trades is not None else ts, key_func)
        keys = [k for k in (order or []) if k in groups] + sorted(k for k in groups if k not in (order or []))
        shown = [fmt_bucket(k, groups[k]) for k in keys if groups[k]["n"] >= MIN_SAMPLES_FOR_BREAKDOWN]
        if shown:
            lines.append(title)
            lines.extend(shown)

    block("  По тегам сетапа:", lambda t: t["setup"])
    block("  По инструментам:", lambda t: t["instrument"])
    block("  По причине выхода:", lambda t: t["exit_reason"] or "(не указана)", ("Стоп", "Тейк", "Вручную", "По времени"))
    block("  По состоянию при входе:", lambda t: t["state"] or "(не указано)", ("Спокойствие", "Усталость", "Азарт"))
    block("  По системе vs дискреция:", lambda t: "По системе" if t["rule_based"] == "да" else "Дискреция" if t["rule_based"] == "нет" else "Не указано")
    fl = [t for t in ts if t["cftc_aligned"] in ("да", "нет")]
    block("  CFTC по потоку:", lambda t: "С потоком" if t["cftc_aligned"] == "да" else "Против потока", trades=fl)
    lv = [t for t in ts if t["cftc_level"] in ("да", "нет")]
    block("  CFTC по уровню:", lambda t: "С большинством" if t["cftc_level"] == "да" else "Против большинства", trades=lv)
    lines.append("  (группы меньше %d сделок не показываются)" % MIN_SAMPLES_FOR_BREAKDOWN)
    lines.append("")
    return lines


def build_message(trades: list, period_start: date, period_end: date, issues: list = None, all_trades: list = None) -> str:
    period_label = f"{period_start.strftime('%d.%m.%Y')} — {period_end.strftime('%d.%m.%Y')}"
    lines = [f"\U0001F4D2 Статистика дневника трейдера за период {period_label}\n"]

    if issues:
        lines.append("\u26A0\uFE0F Проверьте данные в таблице:")
        for issue in issues[:MAX_ISSUES_SHOWN]:
            lines.append(f"  • {issue}")
        if len(issues) > MAX_ISSUES_SHOWN:
            lines.append(f"  …и ещё {len(issues) - MAX_ISSUES_SHOWN}")
        lines.append("")

    if not trades:
        lines.append("За этот период закрытых сделок в таблице не найдено.")
        lines.append("")
        lines.extend(open_positions_section(date.today()))
        return "\n".join(lines)

    overall = _bucket_stats(trades)
    sign = "+" if overall["total_r"] >= 0 else ""
    lines.append(
        f"Всего сделок: {overall['n']}\n"
        f"Винрейт: {overall['win_rate']:.0f}%\n"
        f"Суммарный результат: {sign}{overall['total_r']:.1f}R\n"
        f"Средний результат на сделку: {overall['avg_r']:+.2f}R\n"
    )

    lines.append("\U0001F4C8 По инструментам:")
    by_instrument = compute_breakdown(trades, lambda t: t["instrument"])
    for instrument, stats in sorted(by_instrument.items(), key=lambda kv: -kv[1]["n"]):
        lines.append(fmt_bucket(instrument, stats))
    lines.append("")

    lines.append("\U0001F4C5 По дням недели (закрытия сделки):")
    by_weekday = compute_breakdown(trades, lambda t: RUSSIAN_WEEKDAYS[t["close_date"].weekday()])
    for wd in RUSSIAN_WEEKDAYS:
        if wd in by_weekday:
            lines.append(fmt_bucket(wd, by_weekday[wd]))
    lines.append("")

    lines.append("\U0001F4CB По системе vs дискреция:")
    by_rule = compute_breakdown(trades, lambda t: "По системе" if t["rule_based"] == "да" else "Дискреция" if t["rule_based"] == "нет" else "Не указано")
    for label in ("По системе", "Дискреция", "Не указано"):
        if label in by_rule:
            lines.append(fmt_bucket(label, by_rule[label]))
    lines.append("")

    flow_trades = [t for t in trades if t["cftc_aligned"] in ("да", "нет")]
    if flow_trades:
        lines.append("\U0001F3AF CFTC по потоку (куда за неделю добавляли контракты):")
        by_flow = compute_breakdown(flow_trades, lambda t: "С потоком" if t["cftc_aligned"] == "да" else "Против потока")
        for label in ("С потоком", "Против потока"):
            if label in by_flow:
                lines.append(fmt_bucket(label, by_flow[label]))
        lines.append("")

    level_trades = [t for t in trades if t["cftc_level"] in ("да", "нет")]
    if level_trades:
        lines.append("\U0001F4CA CFTC по уровню (на чьей стороне большинство позиций):")
        by_level = compute_breakdown(level_trades, lambda t: "С большинством" if t["cftc_level"] == "да" else "Против большинства")
        for label in ("С большинством", "Против большинства"):
            if label in by_level:
                lines.append(fmt_bucket(label, by_level[label]))
        lines.append("")

    both_trades = [t for t in trades if t["cftc_aligned"] in ("да", "нет") and t["cftc_level"] in ("да", "нет")]
    if both_trades:
        lines.append("\U0001F9E9 CFTC: поток + уровень вместе:")
        def combo(t):
            flow = "С потоком" if t["cftc_aligned"] == "да" else "Против потока"
            level = "с большинством" if t["cftc_level"] == "да" else "против большинства"
            return f"{flow}, {level}"
        by_combo = compute_breakdown(both_trades, combo)
        order = ["С потоком, с большинством", "С потоком, против большинства",
                 "Против потока, с большинством", "Против потока, против большинства"]
        for label in order:
            if label in by_combo:
                lines.append(fmt_bucket(label, by_combo[label]))
        lines.append("")

    # Negative durations come from a date/time typo (already flagged at the top);
    # duration_section leaves those rows out instead of miscounting them.
    lines.extend(money_section(trades))
    lines.extend(carry_section(trades))
    lines.extend(open_positions_section(date.today()))
    lines.extend(duration_section(trades))
    lines.extend(mae_mfe_section(trades))
    lines.extend(time_to_progress_section(trades))
    lines.extend(equity_curve_section(all_trades if all_trades is not None else trades))

    exit_trades = [t for t in trades if t["exit_reason"]]
    if exit_trades:
        lines.append("\U0001F6AA По причине выхода:")
        by_exit = compute_breakdown(exit_trades, lambda t: t["exit_reason"])
        ordered = [k for k in ("Стоп", "Тейк", "Вручную", "По времени") if k in by_exit]
        ordered += sorted(k for k in by_exit if k not in ordered)
        for label in ordered:
            lines.append(fmt_bucket(label, by_exit[label]))
        lines.append("")

    rr_trades = [t for t in trades if t["planned_rr"] is not None]
    if rr_trades:
        avg_rr = sum(t["planned_rr"] for t in rr_trades) / len(rr_trades)
        winners = [t for t in rr_trades if t["result_r"] > 0]
        lines.append("\U0001F4D0 План vs факт (сделки с заданными стопом и целью):")
        if len(rr_trades) < MIN_SAMPLES_FOR_BREAKDOWN:
            lines.append(f"  недостаточно данных ({len(rr_trades)} сделок)")
        else:
            lines.append(f"  Средний плановый R:R: 1:{avg_rr:.1f} ({len(rr_trades)} сделок)")
            if winners:
                avg_win = sum(t["result_r"] for t in winners) / len(winners)
                lines.append(f"  Средний фактический результат выигрышей: {avg_win:+.2f}R")
            losers = [t for t in rr_trades if t["result_r"] < 0]
            if losers:
                avg_loss = sum(t["result_r"] for t in losers) / len(losers)
                lines.append(f"  Средний фактический результат проигрышей: {avg_loss:+.2f}R")
        lines.append("")

    state_trades = [t for t in trades if t["state"]]
    if state_trades:
        lines.append("\U0001F9E0 По состоянию при входе:")
        by_state = compute_breakdown(state_trades, lambda t: t["state"])
        ordered = [k for k in ("Спокойствие", "Усталость", "Азарт") if k in by_state]
        ordered += sorted(k for k in by_state if k not in ordered)
        for label in ordered:
            lines.append(fmt_bucket(label, by_state[label]))
        lines.append("")

    lines.append("\U0001F3F7 По тегам сетапа:")
    by_setup = compute_breakdown(trades, lambda t: t["setup"])
    setup_items = sorted(by_setup.items(), key=lambda kv: -kv[1]["n"])
    shown_any = False
    for setup, stats in setup_items:
        if stats["n"] >= MIN_SAMPLES_FOR_BREAKDOWN:
            lines.append(fmt_bucket(setup, stats))
            shown_any = True
    if not shown_any:
        lines.append(f"  Пока нет тегов с {MIN_SAMPLES_FOR_BREAKDOWN}+ сделками для сравнения.")

    lines.append("")
    lines.extend(all_time_section(all_trades if all_trades is not None else trades))
    lines.append(
        "\n\u26A0\uFE0F Статистика считается по вашим собственным данным из таблицы, "
        "без каких-либо внешних сигналов — чем больше сделок, тем надёжнее выводы."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------

def split_message(text: str, max_len: int = 3900) -> list:
    """Split a long report into Telegram-sized parts at blank lines (never mid-block)."""
    if len(text) <= max_len:
        return [text]
    parts, cur = [], ""
    for block in text.split("\n\n"):
        while len(block) > max_len:  # a single block longer than the limit: cut at a line break
            cut = block.rfind("\n", 0, max_len)
            cut = cut if cut > 0 else max_len
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(block[:cut])
            block = block[cut:].lstrip("\n")
        cand = f"{cur}\n\n{block}" if cur else block
        if len(cand) > max_len:
            parts.append(cur)
            cur = block
        else:
            cur = cand
    if cur:
        parts.append(cur)
    return parts


def send_telegram_message(text: str) -> None:
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set. "
            "Set them as GitHub repo secrets (see README)."
        )
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    parts = split_message(text)  # Telegram rejects messages over 4096 characters
    for i, part in enumerate(parts, 1):
        if len(parts) > 1:
            part = f"({i}/{len(parts)})\n{part}"
        resp = requests.post(url, data={"chat_id": CHAT_ID, "text": part}, timeout=20)
        resp.raise_for_status()


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main() -> None:
    today = datetime.now(timezone.utc).date()
    period_start, period_end = previous_month_bounds(today)

    all_rows, skipped = fetch_journal_rows()
    trades = [r for r in all_rows if period_start <= r["close_date"] <= period_end]

    # Flag problems in the reported period and anything closed since
    # (so a typo in a trade that closed this month gets caught before
    # next month's report, not after).
    issues = list(skipped)
    for r in all_rows:
        if r["close_date"] >= period_start:
            label = f"{r['close_date'].strftime('%d.%m.%Y')} {r['instrument']}"
            for problem in r["issues"]:
                issues.append(f"{label}: {problem}")

    print(
        f"Diagnostic: {len(all_rows)} total rows in sheet, {len(trades)} trades closed in "
        f"{period_start}..{period_end}, {len(issues)} data issue(s) flagged."
    )

    message = build_message(trades, period_start, period_end, issues, all_trades=all_rows)
    send_telegram_message(message)
    print("Journal stats report sent.")


if __name__ == "__main__":
    main()
