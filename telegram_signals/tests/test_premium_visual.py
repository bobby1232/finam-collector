"""Render DEMO baselines and verify data-driven geometry and one-page PDF export."""

import re
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image, ImageChops, ImageStat
from playwright.async_api import async_playwright

from telegram_signals.reports.charts import candle_chart, volume_chart
from telegram_signals.reports.renderer import build_html, render_pdf, render_png
from telegram_signals.tests.premium_fixtures import CASES, make_report

BASELINES = Path(__file__).parent / "visual-baselines"
ZONE = ZoneInfo("Europe/Moscow")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_premium_card_matches_demonstration_baseline(case):
    report = make_report(case)
    screenshot = await render_png(report)
    with Image.open(BytesIO(screenshot)) as actual, Image.open(BASELINES / f"{case}.png") as base:
        assert actual.width == 1080
        assert 1400 <= actual.height <= 2600
        assert abs(actual.height / actual.width - base.height / base.width) < 0.06
        scaled = actual.convert("RGB").resize(base.size, Image.Resampling.LANCZOS)
        difference = ImageChops.difference(scaled, base.convert("RGB"))
        assert sum(ImageStat.Stat(difference).mean) / (3 * 255) < 0.035


@pytest.mark.asyncio
async def test_cyrillic_and_layout_fit_photo_and_pdf():
    report = make_report("wait-long")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 960, "height": 1920}, offline=True)
            await page.set_content(build_html(report, width=960))
            await page.evaluate("document.fonts.ready")
            assert await page.get_by_role("heading", name="Анализ входа в позицию").is_visible()
            assert await page.evaluate("document.fonts.check('16px Inter', 'Анализ')")
            boxes = await page.locator("main > *").evaluate_all(
                "(nodes) => nodes.map(n => n.getBoundingClientRect().toJSON())"
            )
            assert all(box["left"] >= 0 and box["right"] <= 960 for box in boxes)
            assert all(
                one["bottom"] <= two["top"] for one, two in zip(boxes, boxes[1:], strict=False)
            )
            assert await page.locator("main").evaluate(
                "(n) => [...n.querySelectorAll('section, table, aside, footer')]"
                ".every(x => x.scrollWidth <= x.clientWidth + 1)"
            )
        finally:
            await browser.close()

    pdf = await render_pdf(report, width=960)
    assert pdf.startswith(b"%PDF-")
    assert len(re.findall(rb"/Type\s*/Page\b", pdf)) == 1


def test_chart_and_volume_present_observed_numeric_values():
    report = make_report("volatile")
    chart = candle_chart(report, ZONE)
    assert len(chart["bars"]) == len(report.candles)
    assert chart["bars"][-1]["partial"]
    assert chart["quote"]["value"] == report.price
    assert chart["quote"]["line"]
    assert all(
        chart["top"] <= bar["high"] <= bar["body_top"] <= bar["low"] <= chart["bottom"]
        for bar in chart["bars"]
    )
    volume = volume_chart(report.volume, ZONE)
    peak = max(row["value"] for row in volume if row["value"] is not None)
    for row in volume:
        assert row["percentage"] == pytest.approx((row["value"] or 0) * 100 / peak, abs=0.001)


@pytest.mark.asyncio
async def test_hms_png_and_pdf_for_cancelled_scenario():
    from dataclasses import replace

    # Synthetic rendering fixture. Production values arrive from the protected API.
    hit = {
        "frequency": 0.4,
        "wilson95": [0.26, 0.55],
        "baseline": {"frequency": 0.32},
        "lift": 1.25,
    }
    report = replace(
        make_report("wait-long"),
        status="SCENARIO INVALIDATED",
        historical_similarity={
            "status": "COMPLETE",
            "requested_start": "2026-09-01T10:00:00Z",
            "requested_end": "2026-12-01T10:00:00Z",
            "actual_depth_days": 90,
            "observations": 600,
            "reference": {"closed_at": "2026-12-01T09:55:00Z"},
            "coverage": {
                "candles": {
                    "records": 1000,
                    "observed_minutes": 1000,
                    "calendar_expected_minutes": 1010,
                },
                "feature_exclusions": {"INSUFFICIENT_WARMUP": 14},
            },
            "diagnostics": {
                "features": 600,
                "candidates": 599,
                "filtered": 40,
                "excluded_before_matching": {"CURRENT_REFERENCE": 1},
                "excluded_by_filter": {"BELOW_SIMILARITY_THRESHOLD": 559},
            },
            "levels": [
                {
                    "matches": 40,
                    "similarity": {"mean": 77, "median": 79},
                    "mean_feature_coverage": 0.8,
                    "horizons": {
                        "15m": {
                            "independent_episodes": 35,
                            "status": "MODERATE_SAMPLE",
                            "points": {"change": {"median": 12}},
                            "excluded": {"OVERLAP": 5},
                            "barriers": {"100.0": {"up": hit, "down": hit}},
                            "change_histogram": [{"min": -20, "max": 8, "count": 10}],
                        }
                    },
                    "trajectory": [{"horizon": "15m", "median": 12, "p10": -20, "p90": 28}],
                    "similarity_histogram": [{"min": 70, "max": 80, "count": 10}],
                }
            ],
        },
        historical_validation={
            "status": "INSUFFICIENT_SAMPLE",
            "source": "Market Replay",
            "diagnostics": {
                "source": {"n": 300, "unlabelled": 12},
                "features": 20,
                "scope_candidates": 8,
                "filtered": 3,
                "valid": 2,
                "excluded_during_replay": {"UNKNOWN_CONTRACT": 4},
                "excluded_before_matching": {"OTHER_SIDE_OR_STATUS": 12},
                "excluded_by_filter": {"BELOW_SIMILARITY_THRESHOLD": 5},
                "excluded_outcomes": {"AMBIGUOUS_BARRIER_ORDER": 1},
            },
        },
    )
    html = build_html(report)
    for label in (
        "Исторические аналоги рынка",
        "Сценарий отменён",
        "Lift",
        "Медианная траектория",
        "Распределение оценок схожести",
        "Частоты достижения положительных",
        "Диагностика исторической выборки",
        "BELOW_SIMILARITY_THRESHOLD (559)",
        "AMBIGUOUS_BARRIER_ORDER (1)",
    ):
        assert label in html
    assert (await render_png(report)).startswith(b"\x89PNG")
    assert (await render_pdf(report)).startswith(b"%PDF")
