#!/usr/bin/env python3
"""Generate the QuarkKeep system architecture diagram.

Follows .github/skills/diagram-design/SKILL.md:
- 16:9 canvas, 12.0 by 6.75 inches at 200 dpi (2400 by 1350 px)
- Light canvas (#f6f7f9), dark rounded cards (#0b0c0e, edge #1c2028)
- Electric blue (#4c6fff) exclusively for the main request path and numbered steps
- Muted grey (#464d5b) for secondary audit and HTTP benchmark paths
- Noto Sans typography, all labels at least 11 pt, at most 9 cards

Usage:
    uv run --with matplotlib python3 tools/make_architecture_diagram.py
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch

# Palette from .github/skills/diagram-design/SKILL.md
CANVAS = "#f6f7f9"
CARD = "#0b0c0e"
CARD_EDGE = "#1c2028"
CARD_TEXT = "#ffffff"
CARD_MUTED = "#8c95a3"
INK = "#111318"
MUTED = "#5e6775"
BLUE = "#4c6fff"
GREY = "#464d5b"

# Subtle neutral zone container on light canvas
ZONE_BG = "#edf0f5"
ZONE_EDGE = "#cfd6e1"

# Canvas geometry (16:9, 1 data unit = 1 inch)
FIG_W = 12.0
FIG_H = 6.75
DPI = 200
MARGIN_X = 0.65
CARD_RADIUS = 0.28

plt.rcParams.update({
    "figure.facecolor": CANVAS,
    "font.family": "sans-serif",
    "font.sans-serif": ["Noto Sans", "DejaVu Sans"],
})


def draw_zone(ax, x: float, y: float, w: float, h: float, label: str) -> None:
    """Draw a subtle labeled grouping zone on the light canvas."""
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0,rounding_size=0.24",
            facecolor=ZONE_BG,
            edgecolor=ZONE_EDGE,
            linewidth=1.1,
            zorder=1,
        )
    )
    ax.text(
        x + 0.22,
        y + h - 0.19,
        label,
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=2,
    )


def draw_card(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    name: str,
    role: str,
    title_size: float = 13.5,
) -> None:
    """Draw a flat dark rounded card with bold white name and muted one-line role."""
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
    cx = x + w / 2.0
    cy = y + h / 2.0
    offset = 0.145 if h >= 0.90 else 0.13
    ax.text(
        cx,
        cy + offset,
        name,
        color=CARD_TEXT,
        fontsize=title_size,
        fontweight=700,
        ha="center",
        va="center",
        zorder=4,
    )
    ax.text(
        cx,
        cy - offset - 0.01,
        role,
        color=CARD_MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        zorder=4,
    )


def draw_step_badge(ax, cx: float, cy: float, number: int) -> None:
    """Draw a small blue numbered circle on the main request path."""
    ax.add_patch(
        Circle(
            (cx, cy),
            radius=0.145,
            facecolor=BLUE,
            edgecolor=CANVAS,
            linewidth=1.4,
            zorder=7,
        )
    )
    ax.text(
        cx,
        cy - 0.008,
        str(number),
        color=CARD_TEXT,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=8,
    )


def draw_arrow(
    ax,
    start: tuple[float, float],
    end: tuple[float, float],
    color: str,
    style: str = "-|>",
    linestyle: str = "-",
    lw: float = 2.2,
    mutation_scale: float = 14.0,
    zorder: int = 5,
) -> None:
    """Draw a clean straight arrow between two points."""
    ax.add_patch(
        FancyArrowPatch(
            start,
            end,
            arrowstyle=style,
            color=color,
            linewidth=lw,
            linestyle=linestyle,
            mutation_scale=mutation_scale,
            shrinkA=0,
            shrinkB=0,
            zorder=zorder,
        )
    )


def draw_ortho_arrow(
    ax,
    points: list[tuple[float, float]],
    color: str,
    lw: float = 2.2,
    linestyle: str = "-",
    zorder: int = 5,
) -> None:
    """Draw a multi-segment orthogonal path ending in an arrowhead."""
    xs = [p[0] for p in points[:-1]]
    ys = [p[1] for p in points[:-1]]
    if len(points) > 2:
        ax.plot(
            xs,
            ys,
            color=color,
            linewidth=lw,
            linestyle=linestyle,
            solid_capstyle="round",
            solid_joinstyle="round",
            zorder=zorder,
        )
    draw_arrow(
        ax,
        points[-2],
        points[-1],
        color=color,
        lw=lw,
        linestyle=linestyle,
        zorder=zorder,
    )


def build_architecture_diagram(output_path: Path) -> None:
    fig = plt.figure(figsize=(FIG_W, FIG_H), dpi=DPI, facecolor=CANVAS)
    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    ax.set_xlim(0.0, FIG_W)
    ax.set_ylim(0.0, FIG_H)
    ax.set_aspect("equal")
    ax.axis("off")

    # Top editorial header
    ax.text(
        MARGIN_X,
        6.34,
        "QuarkKeep Architecture",
        color=INK,
        fontsize=28,
        fontweight=900,
        ha="left",
        va="top",
    )
    ax.text(
        MARGIN_X,
        5.68,
        "Policy-gated local AI and MCP gateway: Quarkus 4 (JDK 25 LTS) vs Python 3.15",
        color=MUTED,
        fontsize=12.0,
        fontweight=500,
        ha="left",
        va="center",
    )

    # Top-right compact legend (aligned cleanly within right margin x=11.35)
    lx = 8.65
    draw_arrow(ax, (lx, 6.18), (lx + 0.42, 6.18), BLUE, lw=2.4, mutation_scale=12.0)
    ax.text(
        lx + 0.52,
        6.18,
        "Main request path (1 to 5)",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )
    draw_arrow(ax, (lx, 5.86), (lx + 0.42, 5.86), GREY, lw=2.0, mutation_scale=12.0)
    ax.text(
        lx + 0.52,
        5.86,
        "Audit log and HTTP bench",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )

    # Middle Gateway Core Zone (contains 3 cards)
    draw_zone(ax, 3.30, 2.34, 5.10, 2.98, "GATEWAY CORE  (SHARED CONTRACTS)")

    # Upper area cards (6 cards)
    # Left: MCP Clients and Agents
    draw_card(ax, 0.65, 3.16, 2.15, 1.08, "MCP Clients", "Local agents and CLI")

    # Middle Gateway Core: Guardrails, Model Router, Policy Gate
    draw_card(ax, 3.50, 3.90, 2.15, 0.96, "Guardrails", "Input, output, retries")
    draw_card(ax, 6.05, 3.90, 2.15, 0.96, "Model Router", "OpenAI client, tool loop")
    draw_card(ax, 3.50, 2.54, 2.15, 0.96, "Policy Gate", "YAML rules, fail-closed")

    # Right: Local Models and SQLite Audit Log
    draw_card(ax, 9.00, 3.90, 2.35, 0.96, "Local Models", "llama.cpp OpenAI API")
    draw_card(ax, 9.00, 2.54, 2.35, 0.96, "SQLite Audit Log", "WAL mode, shared DDL")

    # Main request path (BLUE arrows + numbered circles 1..5, zero crossings)
    # 1: MCP Clients -> Policy Gate
    draw_ortho_arrow(
        ax,
        [(2.80, 3.40), (3.06, 3.40), (3.06, 3.02), (3.48, 3.02)],
        color=BLUE,
    )
    draw_step_badge(ax, 3.06, 3.02, 1)

    # 2: Policy Gate -> Model Router
    draw_ortho_arrow(
        ax,
        [(5.65, 3.24), (7.125, 3.24), (7.125, 3.88)],
        color=BLUE,
    )
    draw_step_badge(ax, 7.125, 3.24, 2)

    # 3: Model Router <-> Local Models
    draw_arrow(
        ax,
        (8.20, 4.38),
        (8.98, 4.38),
        color=BLUE,
        style="<|-|>",
        lw=2.2,
    )
    draw_step_badge(ax, 8.70, 4.72, 3)

    # 4: Model Router -> Guardrails
    draw_arrow(
        ax,
        (6.05, 4.38),
        (5.67, 4.38),
        color=BLUE,
        style="-|>",
        lw=2.2,
    )
    draw_step_badge(ax, 5.85, 4.72, 4)

    # 5: Guardrails -> MCP Clients (verified response)
    draw_ortho_arrow(
        ax,
        [(3.50, 4.38), (3.06, 4.38), (3.06, 3.98), (2.82, 3.98)],
        color=BLUE,
    )
    draw_step_badge(ax, 3.06, 4.38, 5)

    # Secondary path (GREY): Policy Gate -> SQLite Audit Log
    draw_arrow(
        ax,
        (5.65, 2.74),
        (8.98, 2.74),
        color=GREY,
        style="-|>",
        lw=2.0,
    )
    ax.text(
        7.30,
        2.56,
        "Audit decision row",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        zorder=6,
    )

    # Bottom Bench Runner Zone (contains 3 cards -> 9 cards total)
    draw_zone(ax, 0.65, 0.65, 10.70, 1.29, "BENCH RUNNER ZONE  (bench/runner.py  HTTP HARNESS)")

    draw_card(ax, 0.85, 0.78, 2.85, 0.80, "setup-quarkus", "Quarkus 4, JDK 25 LTS", title_size=13.0)
    draw_card(ax, 4.55, 0.78, 2.90, 0.80, "Bench Runner", "Cold start, RSS, fan-out", title_size=13.0)
    draw_card(ax, 8.30, 0.78, 2.85, 0.80, "setup-python", "Python 3.15, FastAPI", title_size=13.0)

    # Secondary HTTP bench arrows (GREY) hitting both setups
    draw_arrow(ax, (4.55, 1.18), (3.72, 1.18), color=GREY, lw=2.0)
    ax.text(
        4.135,
        1.35,
        "HTTP",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
    )
    draw_arrow(ax, (7.45, 1.18), (8.28, 1.18), color=GREY, lw=2.0)
    ax.text(
        7.865,
        1.35,
        "HTTP",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
    )

    # Dashed grey connector showing both setups implement Gateway Core
    draw_arrow(
        ax,
        (5.87, 1.94),
        (5.87, 2.32),
        color=GREY,
        linestyle="--",
        lw=1.7,
        mutation_scale=12.0,
    )
    ax.text(
        6.04,
        2.13,
        "Both setups implement Gateway Core",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="left",
        va="center",
    )

    # Footer caption
    ax.text(
        MARGIN_X,
        0.32,
        "Production baselines: Temurin 25 LTS and Mandrel 25 vs CPython 3.15 via uv  |  contracts/ shared schemas  |  2026-12-09",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="left",
        va="center",
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, facecolor=CANVAS, dpi=DPI)
    plt.close(fig)


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    out = repo_root / "docs" / "img" / "2026-12-09-quarkkeep-architecture.png"
    build_architecture_diagram(out)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
