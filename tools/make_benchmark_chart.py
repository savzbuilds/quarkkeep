#!/usr/bin/env python3
"""Render the QuarkKeep 3-way benchmark chart from bench/results/summary.json.

Reads the summary written by ``bench/run_all.py`` and draws one 16:9 image with
three panels: throughput, tail latency, and memory footprint. The visual
language matches ``tools/make_architecture_diagram.py`` and the diagram-design
standard: light canvas (#f6f7f9), dark rounded cards (#0b0c0e, edge #1c2028),
Noto Sans, one blue accent reserved for the winner (``quarkus-native``), slate
for ``quarkus-jvm``, and amber for ``python-cpython`` so all three series stay
high contrast on a dark card.

Usage::

    uv run --with matplotlib python3 tools/make_benchmark_chart.py
    uv run --with matplotlib python3 tools/make_benchmark_chart.py --input bench/results/summary.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
from matplotlib.ticker import MaxNLocator

REPO_ROOT = Path(__file__).resolve().parent.parent

# Palette, identical to tools/make_architecture_diagram.py and the diagram
# standard: one blue accent for the winner, neutral slate and amber for the
# other two series so every line reads clearly on the dark card.
CANVAS = "#f6f7f9"
CARD = "#0b0c0e"
CARD_EDGE = "#1c2028"
CARD_TEXT = "#ffffff"
CARD_MUTED = "#8c95a3"
CARD_BASELINE = "#1f242d"
INK = "#111318"
MUTED = "#5e6775"
BLUE = "#4c6fff"
SLATE = "#94a3b8"
AMBER = "#f59e0b"

SERIES_COLOR = {
    "python-cpython": AMBER,
    "quarkus-jvm": SLATE,
    "quarkus-native": BLUE,
}
FALLBACK_COLORS = (AMBER, SLATE, BLUE)

# Canvas geometry: 16:9, 1 data unit = 1 inch, 200 dpi export (2400 by 1350 px).
FIG_W = 12.0
FIG_H = 6.75
DPI = 200
MARGIN_X = 0.65
CARD_RADIUS = 0.28

TITLE_Y = 6.36
SUBTITLE_Y = 5.72
LEGEND_Y = 5.34
CARD_TOP = 5.02
CARD_BOTTOM = 1.30
CARD_GAP = 0.30
CARD_COUNT = 3
# Vertical extent of every panel plot area in inches, derived from the card
# geometry so value labels can be spaced by real pixel height.
PLOT_HEIGHT_IN = (CARD_TOP - 0.58) - (CARD_BOTTOM + 0.58)
CARD_W = (FIG_W - 2 * MARGIN_X - CARD_GAP * (CARD_COUNT - 1)) / CARD_COUNT

plt.rcParams.update({
    "figure.facecolor": CANVAS,
    "font.family": "sans-serif",
    "font.sans-serif": ["Noto Sans", "DejaVu Sans"],
})


# ---------------------------------------------------------------------------
# Summary extraction
# ---------------------------------------------------------------------------


def load_summary(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(
            f"error: {path} not found. Run 'cd bench && uv run python run_all.py' first."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def series_color(stack: str, index: int) -> str:
    return SERIES_COLOR.get(stack, FALLBACK_COLORS[index % len(FALLBACK_COLORS)])


def tier_values(target: dict, key: str) -> list[float]:
    return [float(tier.get(key, 0.0)) for tier in target.get("load", {}).get("tiers", [])]


def tier_concurrencies(target: dict) -> list[int]:
    return [int(tier.get("concurrency", 0)) for tier in target.get("load", {}).get("tiers", [])]


def peak_mem_mib(target: dict) -> float:
    """Peak container memory: the reported peak, else the max per-tier sample."""
    reported = target.get("peak_mem_mib")
    if isinstance(reported, (int, float)) and reported > 0:
        return float(reported)
    samples = [
        float(tier.get("container_mem_after") or 0.0)
        for tier in target.get("load", {}).get("tiers", [])
    ]
    return max(samples, default=0.0)


def peak_concurrency(target: dict) -> int:
    reported = target.get("peak_mem_concurrency")
    if isinstance(reported, int) and reported > 0:
        return reported
    tiers = tier_concurrencies(target)
    return tiers[-1] if tiers else 0


def peak_rps(target: dict) -> float:
    reported = target.get("peak_rps")
    if isinstance(reported, (int, float)) and reported > 0:
        return float(reported)
    values = tier_values(target, "rps")
    return max(values, default=0.0)


def short_policy_sha(summary: dict) -> str:
    digest = summary.get("policy_sha256", "")
    if isinstance(digest, str) and digest:
        return digest[:12]
    return "unknown"


# ---------------------------------------------------------------------------
# Drawing primitives
# ---------------------------------------------------------------------------


def draw_card(ax, x: float, y: float, w: float, h: float, title: str, takeaway: str, takeaway_color: str) -> None:
    """Dark rounded panel card with a bold title and a right-aligned takeaway."""
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle=f"round,pad=0,rounding_size={CARD_RADIUS}",
            facecolor=CARD,
            edgecolor=CARD_EDGE,
            linewidth=1.0,
            zorder=3,
        )
    )
    header_y = y + h - 0.30
    ax.text(
        x + 0.24,
        header_y,
        title,
        color=CARD_TEXT,
        fontsize=12.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=4,
    )
    ax.text(
        x + w - 0.24,
        header_y,
        takeaway,
        color=takeaway_color,
        fontsize=10.0,
        fontweight=700,
        ha="right",
        va="center",
        zorder=4,
    )


def card_axes(fig, x: float, w: float):
    """Create a transparent plotting axes inside one card, in figure fractions."""
    # Wide left inset so the y tick labels stay inside the dark card.
    plot_left = x + 0.55
    plot_width = w - 0.73
    plot_bottom = CARD_BOTTOM + 0.58
    plot_top = CARD_TOP - 0.58
    return fig.add_axes(
        [
            plot_left / FIG_W,
            plot_bottom / FIG_H,
            plot_width / FIG_W,
            (plot_top - plot_bottom) / FIG_H,
        ],
        facecolor="none",
    )


def style_axes(ax) -> None:
    """Dark-card axes styling: no spines except a hairline baseline, muted ticks."""
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(CARD_BASELINE)
    ax.spines["bottom"].set_linewidth(1.0)
    ax.tick_params(colors=CARD_MUTED, labelsize=10.0, length=0, pad=5.0)
    ax.grid(axis="y", color=CARD_BASELINE, linewidth=0.9)
    ax.set_axisbelow(True)


def draw_legend_row(ax, fig, y: float, right_x: float, entries: list[tuple[str, str]], fontsize: float = 11.0) -> None:
    """Right-aligned legend row of rounded swatches plus bold labels."""
    swatch = 0.17
    gap_label = 0.10
    gap_entry = 0.34
    renderer = fig.canvas.get_renderer()

    widths: list[float] = []
    for label, _ in entries:
        probe = ax.text(0.0, -5.0, label, fontsize=fontsize, fontweight=700, ha="left", va="center")
        widths.append(probe.get_window_extent(renderer=renderer).width / fig.dpi)
        probe.remove()

    total = sum(widths) + len(entries) * (swatch + gap_label) + (len(entries) - 1) * gap_entry
    cursor = right_x - total
    for (label, color), width in zip(entries, widths):
        ax.add_patch(
            FancyBboxPatch(
                (cursor, y - swatch / 2.0),
                swatch,
                swatch,
                boxstyle="round,pad=0,rounding_size=0.05",
                facecolor=color,
                edgecolor="none",
                zorder=4,
            )
        )
        ax.text(
            cursor + swatch + gap_label,
            y,
            label,
            color=MUTED,
            fontsize=fontsize,
            fontweight=700,
            ha="left",
            va="center",
            zorder=4,
        )
        cursor += swatch + gap_label + width + gap_entry


def label_gap_data(ax, fontsize: float) -> float:
    """Minimum vertical separation between two value labels, in data units.

    Derived from the real pixel height of the plot area so the gap always fits
    the text, whatever the y range happens to be.
    """
    y_min, y_max = ax.get_ylim()
    units_per_pixel = (y_max - y_min) / (PLOT_HEIGHT_IN * DPI)
    return units_per_pixel * (fontsize / 72.0) * DPI * 1.22


def stack_label_ys(values: list[float], gap: float) -> list[float]:
    """Lift colliding value labels into ordered lanes with a minimum separation.

    ``values`` are the y positions of one x index across all series. Labels are
    visited low to high and each is pushed up only as far as needed to keep
    ``gap`` of separation from the label below it, so near-identical series stay
    readable instead of overprinting while the label order still matches the
    value order. The returned lanes keep the input order.
    """
    lanes = [0.0] * len(values)
    previous = float("-inf")
    for index in sorted(range(len(values)), key=lambda position: values[position]):
        lane = max(values[index] + gap, previous + gap)
        lanes[index] = lane
        previous = lane
    return lanes


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------


def draw_line_panel(
    ax,
    x_index: list[int],
    x_labels: list[str],
    series: list[tuple[str, str, list[float]]],
    axis_caption: str,
) -> None:
    """One concurrency line chart with collision-free value labels."""
    style_axes(ax)
    all_values = [value for _, _, values in series for value in values]
    y_max = max(all_values) if all_values else 1.0
    ax.set_xlim(-0.35, (len(x_index) - 1) + 0.35)
    ax.set_ylim(0.0, y_max * 1.34)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=3))
    ax.set_xticks(x_index)
    ax.set_xticklabels(x_labels)
    ax.yaxis.set_major_formatter(lambda value, _pos: f"{value:,.0f}")

    label_size = 9.0
    gap = label_gap_data(ax, label_size)
    halo = [pe.withStroke(linewidth=2.4, foreground=CARD)]
    for stack, color, values in series:
        ax.plot(
            x_index,
            values,
            color=color,
            linewidth=2.6,
            marker="o",
            markersize=5.5,
            markerfacecolor=color,
            markeredgecolor=CARD,
            markeredgewidth=1.2,
            solid_capstyle="round",
            zorder=5,
        )

    # Value labels: one lane assignment per x index across every series.
    for position, x in enumerate(x_index):
        column = [values[position] for _, _, values in series]
        lanes = stack_label_ys(column, gap)
        for (stack, color, values), lane in zip(series, lanes):
            ax.text(
                x,
                lane,
                f"{values[position]:,.1f}",
                color=color,
                fontsize=label_size,
                fontweight=700,
                ha="center",
                va="bottom",
                zorder=6,
                path_effects=halo,
            )

    ax.text(
        0.5,
        -0.13,
        axis_caption,
        transform=ax.transAxes,
        color=CARD_MUTED,
        fontsize=10.5,
        fontweight=500,
        ha="center",
        va="top",
    )


def draw_footprint_panel(
    ax,
    stacks: list[str],
    colors: list[str],
    idle: list[float],
    peak: list[float],
    peak_label: str,
) -> None:
    """Grouped bar chart: idle container memory and peak memory at top concurrency."""
    style_axes(ax)
    peak_max = max(peak) if peak else 1.0
    groups = [0.0, 1.0]
    bar_width = 0.24
    offsets = [(index - (len(stacks) - 1) / 2.0) * (bar_width + 0.045) for index in range(len(stacks))]

    for group_x, values in zip(groups, (idle, peak)):
        for stack, color, offset, value in zip(stacks, colors, offsets, values):
            ax.bar(
                group_x + offset,
                value,
                width=bar_width,
                color=color,
                edgecolor="none",
                zorder=4,
            )
            ax.text(
                group_x + offset,
                value + peak_max * 0.035,
                f"{value:,.1f}",
                color=CARD_TEXT,
                fontsize=9.0,
                fontweight=700,
                ha="center",
                va="bottom",
                zorder=6,
                path_effects=[pe.withStroke(linewidth=2.4, foreground=CARD)],
            )

    ax.set_xlim(-0.62, 1.62)
    ax.set_ylim(0.0, peak_max * 1.26)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=3))
    ax.yaxis.set_major_formatter(lambda value, _pos: f"{value:,.0f}")
    ax.set_xticks(groups)
    ax.set_xticklabels(["Idle RAM", peak_label])

    ax.text(
        0.5,
        -0.13,
        "container memory, MiB",
        transform=ax.transAxes,
        color=CARD_MUTED,
        fontsize=10.5,
        fontweight=500,
        ha="center",
        va="top",
    )


# ---------------------------------------------------------------------------
# Chart assembly
# ---------------------------------------------------------------------------


def build_chart(summary: dict, output_path: Path) -> None:
    targets = [target for target in summary.get("targets", []) if target.get("load", {}).get("tiers")]
    if not targets:
        raise SystemExit("error: summary.json carries no load tiers to chart")

    stacks = [str(target.get("stack", f"target-{index}")) for index, target in enumerate(targets)]
    colors = [series_color(stack, index) for index, stack in enumerate(stacks)]
    concurrencies = tier_concurrencies(targets[0])
    x_index = list(range(len(concurrencies)))
    x_labels = [str(value) for value in concurrencies]
    peak_c = peak_concurrency(targets[0])

    fig = plt.figure(figsize=(FIG_W, FIG_H), dpi=DPI, facecolor=CANVAS)
    backdrop = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    backdrop.set_xlim(0.0, FIG_W)
    backdrop.set_ylim(0.0, FIG_H)
    backdrop.set_aspect("equal")
    backdrop.axis("off")

    # Editorial header
    backdrop.text(
        MARGIN_X,
        TITLE_Y,
        "QuarkKeep 3-Way Benchmark",
        color=INK,
        fontsize=27,
        fontweight=900,
        ha="left",
        va="top",
    )
    backdrop.text(
        MARGIN_X,
        SUBTITLE_Y,
        "Sequential containerized sweep, one gateway at a time, identical resource ceilings and fixed-seed traffic",
        color=MUTED,
        fontsize=11.5,
        fontweight=500,
        ha="left",
        va="center",
    )
    draw_legend_row(
        backdrop,
        fig,
        LEGEND_Y,
        FIG_W - MARGIN_X,
        [(stack, color) for stack, color in zip(stacks, colors)],
    )

    # Panel 1: throughput
    rps = {stack: tier_values(target, "rps") for stack, target in zip(stacks, targets)}
    peak_stack_index = max(range(len(stacks)), key=lambda index: peak_rps(targets[index]))
    draw_card(
        backdrop,
        MARGIN_X,
        CARD_BOTTOM,
        CARD_W,
        CARD_TOP - CARD_BOTTOM,
        "THROUGHPUT (req/s)",
        f"peak {peak_rps(targets[peak_stack_index]):,.1f}",
        colors[peak_stack_index],
    )
    draw_line_panel(
        card_axes(fig, MARGIN_X, CARD_W),
        x_index,
        x_labels,
        [(stack, color, rps[stack]) for stack, color in zip(stacks, colors)],
        "concurrency (C)",
    )

    # Panel 2: tail latency
    p99 = {stack: tier_values(target, "p99_ms") for stack, target in zip(stacks, targets)}
    last_index = len(concurrencies) - 1
    best_p99_index = min(range(len(stacks)), key=lambda index: p99[stacks[index]][last_index])
    middle_x = MARGIN_X + CARD_W + CARD_GAP
    draw_card(
        backdrop,
        middle_x,
        CARD_BOTTOM,
        CARD_W,
        CARD_TOP - CARD_BOTTOM,
        "P99 LATENCY (ms)",
        f"best {p99[stacks[best_p99_index]][last_index]:,.1f} ms",
        colors[best_p99_index],
    )
    draw_line_panel(
        card_axes(fig, middle_x, CARD_W),
        x_index,
        x_labels,
        [(stack, color, p99[stack]) for stack, color in zip(stacks, colors)],
        "concurrency (C)",
    )

    # Panel 3: footprint
    right_x = MARGIN_X + 2 * (CARD_W + CARD_GAP)
    idle = [float(target.get("idle_mem_mib", 0.0)) for target in targets]
    peak = [peak_mem_mib(target) for target in targets]
    leanest_index = min(range(len(stacks)), key=lambda index: idle[index])
    draw_card(
        backdrop,
        right_x,
        CARD_BOTTOM,
        CARD_W,
        CARD_TOP - CARD_BOTTOM,
        "MEMORY (MiB)",
        f"{idle[leanest_index]:,.1f} MiB idle",
        colors[leanest_index],
    )
    draw_footprint_panel(
        card_axes(fig, right_x, CARD_W),
        stacks,
        colors,
        idle,
        peak,
        f"Peak at C={peak_c}",
    )

    # Footer: exact test parameters, one message per line, no line overruns the canvas.
    parameters = summary.get("parameters", {})
    cpus = parameters.get("cpus", "2.0")
    memory = parameters.get("memory", "512m")
    requests_per_tier = parameters.get("requests_per_tier", 128)
    total_errors = sum(int(target.get("total_errors", 0)) for target in targets)
    smoke_ok = all(
        target.get("smoke", {}).get("passed_cases") == target.get("smoke", {}).get("total_cases")
        for target in targets
    )
    smoke_cases = targets[0].get("smoke", {}).get("total_cases", 0)
    smoke_name = targets[0].get("smoke", {}).get("suite_name", "smoke")

    parameters_line = (
        f"{cpus} CPU and {memory} per container, sequential runs, {requests_per_tier} requests per tier, "
        f"{total_errors} errors"
    )
    if smoke_ok:
        parameters_line += f", {smoke_name} {smoke_cases}/{smoke_cases}"

    workload = str(parameters.get("workload", "mixed"))
    workload_line = {
        "mixed": (
            "mixed workload: 50% 4 KB chat with guardrail scan, 30% tool call with SQLite WAL write, "
            "20% prompt-injection 403 block"
        ),
        "chat-heavy": "workload: 100% 4 KB chat prompts scanned by the input and output guardrails",
        "tool-audit": "workload: 100% tool-call round trips with a SQLite WAL audit write",
    }.get(workload, f"workload: {workload}")

    parity_line = (
        f"identical policy_sha256 {short_policy_sha(summary)} on all three gateways, "
        f"generated by bench/run_all.py on {summary.get('timestamp_utc', '')[:10]}"
    )

    footer = [
        (parameters_line, INK, 700, 11.0, 0.95),
        (workload_line, MUTED, 500, 10.5, 0.66),
        (parity_line, MUTED, 500, 10.0, 0.37),
    ]
    for text, color, weight, size, y in footer:
        backdrop.text(
            MARGIN_X,
            y,
            text,
            color=color,
            fontsize=size,
            fontweight=weight,
            ha="left",
            va="center",
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, facecolor=CANVAS, dpi=DPI)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Render the QuarkKeep 3-way benchmark chart.")
    parser.add_argument("--input", default=str(REPO_ROOT / "bench" / "results" / "summary.json"))
    parser.add_argument("--output", default=str(REPO_ROOT / "docs" / "img" / "quarkkeep-3way-benchmark.png"))
    args = parser.parse_args()

    summary = load_summary(Path(args.input))
    output_path = Path(args.output)
    build_chart(summary, output_path)
    print(f"Wrote {output_path}")


if __name__ == "__main__":
    main()
