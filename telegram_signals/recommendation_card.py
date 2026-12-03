"""A mobile-readable entry report for Telegram."""

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from finam_mcp.market import MOSCOW

from .card import FONT_PATHS, number
from .recommendation import INTERVALS, EntryReport, Scenario

PAPER = "#edf2f7"
WHITE = "#ffffff"
NAVY = "#12233b"
INK = "#162c45"
DIM = "#4d6580"
GRID = "#e3ebf3"
TEAL = "#006354"
TEAL_SOFT = "#e1f4ee"
AMBER = "#fff0d3"
WIDTH = 1040
LEFT, RIGHT = 42, 998


class Layout:
    def __init__(self):
        regular = next((path for path in FONT_PATHS if path.exists()), None)
        if regular is None:
            raise RuntimeError("Cyrillic font unavailable")
        bold_name = "DejaVuSans-Bold.ttf" if regular.name.startswith("DejaVu") else "Arial Bold.ttf"
        bold = regular.with_name(bold_name)
        self.image = Image.new("RGB", (WIDTH, 2700), PAPER)
        self.draw = ImageDraw.Draw(self.image)
        self.small = ImageFont.truetype(str(regular), 24)
        self.medium = ImageFont.truetype(str(regular), 28)
        self.bold = ImageFont.truetype(str(bold if bold.exists() else regular), 30)
        self.hero = ImageFont.truetype(str(bold if bold.exists() else regular), 50)
        self.y = 0

    def wrap(self, text: str, width: int) -> list[str]:
        rows = [""]
        for word in text.split():
            merged = f"{rows[-1]} {word}".strip()
            if rows[-1] and self.draw.textlength(merged, font=self.small) > width:
                rows.append(word)
            else:
                rows[-1] = merged
        return rows

    def header(self, report: EntryReport) -> None:
        self.draw.rectangle((0, 0, WIDTH, 330), fill=NAVY)
        self.draw.rectangle((0, 0, WIDTH, 8), fill="#34c8a9")
        x = LEFT + 28
        self.draw.text(
            (x, 30), "FINAM COLLECTOR  /  РЫНОЧНЫЙ СРЕЗ", font=self.small, fill="#acc0d9"
        )
        self.draw.text((x, 66), "Рекомендация по входу", font=self.hero, fill=WHITE)
        stamp = report.time.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
        self.draw.text((x, 139), f"{report.symbol}   ·   {stamp}", font=self.medium, fill="#d0dfef")

        self.draw.rounded_rectangle((LEFT, 192, RIGHT, 316), 18, fill="#203853")
        self.draw.text((x, 209), number(report.price), font=self.hero, fill=WHITE)
        quote_time = (
            report.price_at.astimezone(MOSCOW).strftime("%H:%M МСК") if report.price_at else "—"
        )
        self.draw.text(
            (x, 272), f"Последняя свеча 1m · {quote_time}", font=self.small, fill="#c0d1e4"
        )
        self.draw.rounded_rectangle((586, 219, 965, 290), 14, fill=TEAL_SOFT)
        self.draw.text((775, 254), report.decision, anchor="mm", font=self.bold, fill=TEAL)
        self.y = 352

    def risk_header(self, report: EntryReport) -> None:
        self.draw.rectangle((0, 0, WIDTH, 198), fill=NAVY)
        self.draw.rectangle((0, 0, WIDTH, 8), fill="#34c8a9")
        x = LEFT + 28
        self.draw.text((x, 30), "FINAM COLLECTOR  /  ЭКОНОМИКА", font=self.small, fill="#acc0d9")
        self.draw.text((x, 66), "Издержки и контроль риска", font=self.hero, fill=WHITE)
        stamp = report.time.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
        self.draw.text((x, 139), f"{report.symbol}   ·   {stamp}", font=self.medium, fill="#d0dfef")
        self.y = 222

    def section(self, title: str) -> None:
        self.draw.text((LEFT + 4, self.y), title, font=self.bold, fill=INK)
        self.y += 45

    def table(self, headers: list[str], rows: list[list[str]], widths: list[int]) -> None:
        for index, row in enumerate([headers, *rows]):
            lines = [self.wrap(text, width - 32) for text, width in zip(row, widths, strict=True)]
            height = max(len(cell) for cell in lines) * 31 + 14
            fill = GRID if index == 0 else WHITE if index % 2 else "#f7f9fc"
            self.draw.rounded_rectangle((LEFT, self.y, RIGHT, self.y + height - 2), 8, fill=fill)
            x = LEFT + 16
            for cell, width in zip(lines, widths, strict=True):
                for i, line in enumerate(cell):
                    self.draw.text((x, self.y + 6 + i * 31), line, font=self.small, fill=INK)
                x += width
            self.y += height
        self.y += 24

    def note(self, lines: list[str], background: str) -> None:
        wrapped = [line for text in lines for line in self.wrap(text, RIGHT - LEFT - 44)]
        height = 28 + len(wrapped) * 33
        self.draw.rounded_rectangle((LEFT, self.y, RIGHT, self.y + height), 12, fill=background)
        for i, line in enumerate(wrapped):
            self.draw.text((LEFT + 21, self.y + 12 + i * 33), line, font=self.small, fill=INK)
        self.y += height + 24

    def finish(self) -> bytes:
        output = BytesIO()
        self.image.crop((0, 0, WIDTH, self.y + 4)).save(output, "PNG", optimize=True)
        return output.getvalue()


def money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " руб."


def trend(values: dict[str, float | None]) -> str:
    close, ema20, ema50 = (values.get(key) for key in ("close", "ema20", "ema50"))
    if close is None or ema20 is None or ema50 is None:
        return "—"
    if close > ema20 > ema50:
        return "Вверх"
    if close < ema20 < ema50:
        return "Вниз"
    return "Боковой"


def scenario_column(scenario: Scenario | None, condition: str) -> list[str]:
    if scenario is None:
        return ["—"] * 5
    entry = number(scenario.low)
    if scenario.high != scenario.low:
        entry += f"–{number(scenario.high)}"
    return [
        entry,
        number(scenario.stop),
        number(scenario.target1),
        number(scenario.target2),
        condition,
    ]


def render_recommendation(report: EntryReport) -> tuple[bytes, bytes]:
    page = Layout()
    page.header(report)
    page.section("Техническая картина")
    indicators = [
        ("RSI 14", "rsi14"),
        ("EMA 20", "ema20"),
        ("EMA 50", "ema50"),
        ("ATR 14", "atr14"),
    ]
    rows = [
        [label, *(number(report.snapshots[frame].get(key)) for frame in INTERVALS)]
        for label, key in indicators
    ]
    rows.append(["Тренд", *(trend(report.snapshots[frame]) for frame in INTERVALS)])
    page.table(["Индикатор", "5 мин", "15 мин", "1 час"], rows, [296, 220, 220, 220])

    page.section("Условные сценарии")
    labels = ["Вход", "Stop Loss", "Take Profit 1", "Take Profit 2", "Подтверждение"]
    long = scenario_column(report.long, "Отскок от поддержки на закрытой 15m")
    short = scenario_column(report.short, "Закрытие 15m ниже поддержки")
    page.table(
        ["Параметр", "LONG на откате", "SHORT при пробое"],
        [list(row) for row in zip(labels, long, short, strict=True)],
        [234, 361, 361],
    )
    page.note([report.summary], AMBER)

    page.section("Ключевые уровни")
    page.table(
        ["Уровень", "Цена"],
        [[label, number(value)] for label, value in report.levels] or [["Нет данных", "—"]],
        [655, 301],
    )

    overview = page.finish()
    page = Layout()
    page.risk_header(report)
    page.section("Модель сделки")
    costs = report.economics
    terms = report.terms
    if costs and terms and report.long:
        scenario = report.long
        page.table(
            ["Модель LONG до TP2", f"{terms.quantity} ед."],
            [
                [
                    "Вход / TP2 / Stop Loss",
                    " / ".join(
                        number(value) for value in (scenario.high, scenario.target2, scenario.stop)
                    ),
                ],
                ["Комиссия за сторону", f"{number(terms.fee_percent)} %"],
                ["Валовой результат по TP2", money(costs.gross)],
                ["Комиссия за цикл по TP2", money(costs.fee_at_target)],
                ["Чистый результат по TP2", money(costs.net)],
                ["Убыток по Stop Loss", money(costs.loss_at_stop)],
                ["Риск / чистый результат", f"1 / {costs.reward_to_risk:.2f}".replace(".", ",")],
                ["Цена безубыточности", number(costs.breakeven)],
            ],
            [505, 451],
        )
    elif terms:
        page.note(["Для расчёта издержек нужен доступный сценарий LONG."], WHITE)
    else:
        page.note(
            ["Расчёт в рублях появится после ввода количества, комиссии за сторону и цены пункта."],
            WHITE,
        )

    page.section("Состояние коллектора")
    page.table(["Показатель", "Статус"], [list(row) for row in report.status], [527, 429])
    page.section("Ограничения анализа")
    page.note([f"• {item}" for item in report.limitations], WHITE)
    return overview, page.finish()
