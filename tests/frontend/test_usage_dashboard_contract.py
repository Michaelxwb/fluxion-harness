import json
from pathlib import Path

SRC = Path("apps/console-platform/frontend/src")


def test_usage_route_and_bilingual_bands() -> None:
    assert 'path="usage"' in (SRC / "App.tsx").read_text()
    module = SRC / "modules/usage-analytics"
    overview = (SRC / "modules/overview-dashboard/pages/OverviewPage.tsx").read_text()
    assert "overview.tabs.usage" in overview
    assert "<UsageDashboard scope={usage.scope}" in overview
    assert "useSearchParams" in overview
    page = (module / "UsageDashboard.tsx").read_text()
    assert "DateRangeFilter" in (module / "Period.tsx").read_text()
    assert "readResults(query, scope, signal)" in page
    assert "groupName:row.name" in page
    assert "data.bands.map" in (module / "Charts.tsx").read_text()
    dynamic_keys = {
        "time", "runObjectHeader", "run", "user", "agent", "inputs", "cached", "rate", "outputs", "total",
        "requests", "channel.WECOM", "channel.WEBCHAT", "channel.MSSWWEB",
    }
    for locale in ("zh-CN", "en-US"):
        labels = json.loads((SRC / f"locales/{locale}.json").read_text())
        assert {f"usage.{key}" for key in dynamic_keys} <= labels.keys()
        assert len({labels[f"usage.band{i}"] for i in range(7)}) == 7


def test_usage_has_one_date_filter_in_tab_bar_and_compact_cache_note() -> None:
    module = SRC / "modules/usage-analytics"
    overview = (SRC / "modules/overview-dashboard/pages/OverviewPage.tsx").read_text()
    page = (module / "UsageDashboard.tsx").read_text()
    toolbar = (module / "UsageToolbar.tsx").read_text()
    assert "tabBarExtraContent={activeTab === 'usage'" in overview
    assert '<UsageToolbar scope={usage.scope}' in overview
    assert toolbar.count("<Period ") == 1
    assert "<Period " not in page
    assert "<h2" not in page
    assert 'className="usage-cache-note"' in (module / "Metrics.tsx").read_text()
    assert "usage.cacheRateDetail" not in (module / "Charts.tsx").read_text()
    for locale in ("zh-CN", "en-US"):
        labels = json.loads((SRC / f"locales/{locale}.json").read_text())
        label = labels["usage.cacheRateDetail"]
        assert label.count("{{inputs}}") == 1
        assert label.count("{{cached}}") == 1
        assert label.index("{{cached}}") < label.index("{{inputs}}")


def test_usage_filters_are_global_and_heatmap_hours_stay_visible() -> None:
    module = SRC / "modules/usage-analytics"
    toolbar = (module / "ResultToolbar.tsx").read_text()
    page = (module / "UsageDashboard.tsx").read_text()
    charts = (module / "Charts.tsx").read_text()
    styles = (module / "usage.css").read_text()
    assert "query.groupName ?? query.group_id" in toolbar
    assert "(['run', 'user', 'agent'] as const)" in toolbar
    assert "usage-filter-band" not in toolbar
    assert "DateRangeFilter" not in toolbar
    assert "readSummary(scope, signal)" in (module / "useUsageDashboard.ts").read_text()
    assert "pageSizeOptions={pageSizes}" in page
    assert "<button" not in charts.split("export function Bands", 1)[1]
    assert 'className="usage-hours-header"' in charts
    assert ".usage-hours-header {\n  position: sticky; top: 0;" in styles
    toolbar_source = (module / "UsageToolbar.tsx").read_text()
    period_source = (module / "Period.tsx").read_text()
    assert "common.search" not in toolbar_source
    assert "common.reset" not in toolbar_source
    assert "event.key === 'Enter'" in toolbar_source
    assert 'label: <span className="usage-band-option">' in toolbar_source
    assert "renderOptionItem" not in toolbar_source
    assert "([1, 7, 30] as const)" in period_source
    assert "overview.range.today" in period_source
    assert "grid-template-columns: 3.5em max-content" in styles
    bands = styles.split(".usage-bands {", 1)[1].split("}", 1)[0]
    row = styles.split(".usage-band-row {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: max-content minmax(0, 1fr) max-content" in bands
    assert "grid-column: 1 / -1" in row and "grid-template-columns: subgrid" in row
    assert styles.count(".usage-band-row {") == 1
    assert ".usage-bar { width: 100%;" in styles


def test_usage_metrics_share_one_panel_and_trend_fills_the_card() -> None:
    module = SRC / "modules/usage-analytics"
    metrics = (module / "Metrics.tsx").read_text()
    styles = (module / "usage.css").read_text()
    chart = (SRC / "modules/overview-dashboard/components/OverviewChart.tsx").read_text()
    assert "usage-kpi-primary" not in metrics + styles
    kpi_style = styles.split(".usage-kpis section {", 1)[1].split("}", 1)[0]
    assert "border: 0;" in kpi_style and ".usage-kpis section + section" in styles
    assert "min-width: 0;" in kpi_style
    assert "overflow-wrap: anywhere;" in styles
    plot_style = styles.split(".usage-plot {", 1)[1].split("}", 1)[0]
    assert "flex: 1 " in plot_style
    assert "height:" not in plot_style
    assert "resize({ width: 'auto', height: 'auto' })" in chart
    assert "key: 'average'" not in metrics
    kpi_grid = styles.split(".usage-kpis {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in kpi_grid
    assert ".usage-chart-row { grid-template-columns: minmax(0, 1.35fr) minmax(360px, .85fr);" in styles


def test_usage_visualization_handles_different_series_and_large_band_counts() -> None:
    module = SRC / "modules/usage-analytics"
    charts = (module / "Charts.tsx").read_text()
    state = (module / "state.ts").read_text()
    assert "yAxis: [" in charts
    assert "yAxisIndex: key === 'outputs' ? 1 : 0" in charts
    assert "compactNumberText(band.requests, i18n.language)" in charts
    assert "notation: 'compact'" in state
    assert "const singleDay = data.start === data.end" in charts
    assert "singleDay ? `${row.slot.slice(11, 13)}:00`" in charts


def test_english_locale_has_no_untranslated_chinese_copy() -> None:
    import re

    labels = json.loads((SRC / "locales/en-US.json").read_text())
    chinese = {
        key: value
        for key, value in labels.items()
        if isinstance(value, str) and re.search(r"[\u4e00-\u9fff]", value)
    }
    assert chinese == {"common.language.zh": "中文"}


def test_usage_scrollbars_are_hidden_while_scroll_behavior_remains() -> None:
    styles = (SRC / "styles/app.css").read_text()
    usage_styles = (SRC / "modules/usage-analytics/usage.css").read_text()
    assert "overflow: auto;" in styles
    assert "overview-view-tabs .semi-tabs-pane::-webkit-scrollbar { width: 0; height: 0; }" in styles
    assert "scrollbar-width: none;" in styles
    assert "overflow: auto;" in usage_styles
    assert ".usage-heat-scroll::-webkit-scrollbar { width: 0; height: 0; }" in usage_styles
