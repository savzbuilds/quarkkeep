#!/usr/bin/env python3
"""Generate the QuarkKeep Milestone 2 guardrail and retry loop animation.

Follows .github/skills/diagram-design/SKILL.md:
- 16:9 canvas, 12.0 by 6.75 inches at 100 dpi (1200 by 675 px)
- Light canvas (#f6f7f9), dark rounded cards (#0b0c0e, edge #1c2028)
- Electric blue (#4c6fff) exclusively for the main path, allowed calls, and active steps
- Muted grey (#464d5b) for denied calls, audit logging, and inactive baseline paths
- Noto Sans typography, all labels at least 11 pt, 6 cards, 5 numbered steps
- Outputs a 5.5 second loop at 12 fps (66 frames):
    docs/img/2026-12-09-quarkkeep-guardrail-loop.gif
    docs/img/2026-12-09-quarkkeep-guardrail-loop.mp4 (when ffmpeg is available)

Usage:
    uv run --with matplotlib --with pillow python3 tools/make_guardrail_animation.py
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch, Rectangle
from PIL import Image

# Palette from .github/skills/diagram-design/SKILL.md
CANVAS = "#f6f7f9"
CARD = "#0b0c0e"
CARD_EDGE = "#1c2028"
CARD_TEXT = "#ffffff"
CARD_MUTED = "#8c95a3"
CARD_BASELINE = "#1f242d"
INK = "#111318"
MUTED = "#5e6775"
BLUE = "#4c6fff"
GREY = "#464d5b"
GREY_VALUE = "#b4bcc8"
RING_TRACK = "#1e222b"

# Subtle neutral zone container on light canvas (matching make_architecture_diagram.py)
ZONE_BG = "#edf0f5"
ZONE_EDGE = "#cfd6e1"
INACTIVE_LINE = "#c5cdd9"

# Canvas geometry (16:9, 1200 by 675 px)
FIG_W = 12.0
FIG_H = 6.75
DPI = 100
MARGIN_X = 0.65
CARD_RADIUS = 0.26

# Animation parameters: 66 frames at 12 fps = 5.50 s loop
FPS = 12
TOTAL_FRAMES = 66

plt.rcParams.update({
    "figure.facecolor": CANVAS,
    "font.family": "sans-serif",
    "font.sans-serif": ["Noto Sans", "DejaVu Sans"],
})


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def smoothstep(t: float) -> float:
    t = clamp01(t)
    return t * t * (3.0 - 2.0 * t)


def segment_progress(frame: int, start: int, end: int) -> float:
    if end <= start:
        return 1.0 if frame >= start else 0.0
    return clamp01((frame - start) / float(end - start))


def lerp_point(
    a: tuple[float, float],
    b: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    t = clamp01(t)
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def sample_polyline(
    points: list[tuple[float, float]],
    t: float,
) -> tuple[float, float]:
    t = clamp01(t)
    lengths: list[float] = []
    total = 0.0
    for i in range(len(points) - 1):
        dx = points[i + 1][0] - points[i][0]
        dy = points[i + 1][1] - points[i][1]
        seg = (dx * dx + dy * dy) ** 0.5
        lengths.append(seg)
        total += seg
    if total == 0.0:
        return points[0]
    target = t * total
    acc = 0.0
    for i, seg in enumerate(lengths):
        if acc + seg >= target or i == len(lengths) - 1:
            local = 0.0 if seg == 0.0 else (target - acc) / seg
            return lerp_point(points[i], points[i + 1], local)
        acc += seg
    return points[-1]


def draw_card(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    name: str,
    role: str,
    active: bool = False,
    accent_color: str = BLUE,
    status_pill: tuple[str, str, str] | None = None,
    alpha: float = 1.0,
    title_size: float = 13.5,
) -> None:
    """Draw a flat dark rounded card with bold white name and muted one-line role."""
    edge_color = accent_color if active else CARD_EDGE
    edge_lw = 2.4 if active else 1.0

    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle=f"round,pad=0,rounding_size={CARD_RADIUS}",
            facecolor=CARD,
            edgecolor=edge_color,
            linewidth=edge_lw,
            alpha=alpha,
            zorder=3,
        )
    )
    cx = x + w / 2.0
    cy = y + h / 2.0
    if status_pill is not None:
        title_y = cy + 0.21
        role_y = cy - 0.02
    else:
        title_y = cy + 0.15
        role_y = cy - 0.16

    ax.text(
        cx,
        title_y,
        name,
        color=CARD_TEXT,
        fontsize=title_size,
        fontweight=700,
        ha="center",
        va="center",
        alpha=alpha,
        zorder=4,
    )
    ax.text(
        cx,
        role_y,
        role,
        color=CARD_MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        alpha=alpha,
        zorder=4,
    )
    if status_pill is not None:
        pill_text, pill_bg, pill_fg = status_pill
        pw = min(w - 0.24, max(1.18, len(pill_text) * 0.096 + 0.28))
        ph = 0.26
        px = cx - pw / 2.0
        py = y + 0.12
        ax.add_patch(
            FancyBboxPatch(
                (px, py),
                pw,
                ph,
                boxstyle="round,pad=0,rounding_size=0.11",
                facecolor=pill_bg,
                edgecolor="none",
                alpha=alpha,
                zorder=4,
            )
        )
        ax.text(
            cx,
            py + ph / 2.0 - 0.005,
            pill_text,
            color=pill_fg,
            fontsize=11.0,
            fontweight=700,
            ha="center",
            va="center",
            alpha=alpha,
            zorder=5,
        )


def draw_placeholder_card(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    label: str,
    alpha: float = 1.0,
) -> None:
    """Draw a subtle light-canvas slot before the final Clean Answer card appears."""
    if alpha <= 0.01:
        return
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle=f"round,pad=0,rounding_size={CARD_RADIUS}",
            facecolor=ZONE_BG,
            edgecolor=ZONE_EDGE,
            linewidth=1.2,
            linestyle="--",
            alpha=alpha,
            zorder=2,
        )
    )
    ax.text(
        x + w / 2.0,
        y + h / 2.0,
        label,
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        alpha=alpha,
        zorder=3,
    )


def draw_step_badge(
    ax,
    cx: float,
    cy: float,
    number: int,
    state: str = "active",
) -> None:
    """Draw a numbered step circle: blue when active or completed, muted when pending."""
    if state == "active":
        bg = BLUE
        fg = CARD_TEXT
        radius = 0.16
    elif state == "done":
        bg = BLUE
        fg = CARD_TEXT
        radius = 0.145
    else:
        bg = INACTIVE_LINE
        fg = CANVAS
        radius = 0.145

    ax.add_patch(
        Circle(
            (cx, cy),
            radius=radius,
            facecolor=bg,
            edgecolor=CANVAS,
            linewidth=1.5,
            zorder=8,
        )
    )
    ax.text(
        cx,
        cy - 0.008,
        str(number),
        color=fg,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=9,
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


def draw_packet(
    ax,
    pos: tuple[float, float],
    color: str,
    radius: float = 0.09,
) -> None:
    """Draw a clean flat traveling packet dot along an active path."""
    ax.add_patch(
        Circle(
            pos,
            radius=radius + 0.03,
            facecolor=CANVAS,
            edgecolor="none",
            zorder=9,
        )
    )
    ax.add_patch(
        Circle(
            pos,
            radius=radius,
            facecolor=color,
            edgecolor="none",
            zorder=10,
        )
    )


def draw_audit_zone(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    show_deny: bool,
    show_allow: bool,
    deny_highlight: bool,
) -> None:
    """Draw the light-canvas SQLite audit log zone (not a dark card)."""
    edge = GREY if deny_highlight else ZONE_EDGE
    lw = 1.8 if deny_highlight else 1.1
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0,rounding_size=0.22",
            facecolor=ZONE_BG,
            edgecolor=edge,
            linewidth=lw,
            zorder=1,
        )
    )
    ax.text(
        x + 0.22,
        y + h - 0.20,
        "SQLITE AUDIT LOG  (WAL)",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=2,
    )

    if not show_deny and not show_allow:
        ax.text(
            x + 0.22,
            y + 0.44,
            "Waiting for policy gate decisions",
            color=MUTED,
            fontsize=11.0,
            fontweight=500,
            ha="left",
            va="center",
            zorder=2,
        )
        return

    if show_deny:
        row_y = y + 0.56
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.20, row_y - 0.12),
                0.78,
                0.24,
                boxstyle="round,pad=0,rounding_size=0.08",
                facecolor=GREY,
                edgecolor="none",
                zorder=2,
            )
        )
        ax.text(
            x + 0.59,
            row_y - 0.005,
            "DENY",
            color=CARD_TEXT,
            fontsize=11.0,
            fontweight=700,
            ha="center",
            va="center",
            zorder=3,
        )
        ax.text(
            x + 1.10,
            row_y,
            "shell.exec  (deny-shell-exec)",
            color=INK if deny_highlight else GREY,
            fontsize=11.0,
            fontweight=700 if deny_highlight else 500,
            ha="left",
            va="center",
            zorder=3,
        )

    if show_allow:
        row_y = y + 0.24
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.20, row_y - 0.12),
                0.78,
                0.24,
                boxstyle="round,pad=0,rounding_size=0.08",
                facecolor=BLUE,
                edgecolor="none",
                zorder=2,
            )
        )
        ax.text(
            x + 0.59,
            row_y - 0.005,
            "ALLOW",
            color=CARD_TEXT,
            fontsize=11.0,
            fontweight=700,
            ha="center",
            va="center",
            zorder=3,
        )
        ax.text(
            x + 1.10,
            row_y,
            "fs.read_file  (/workspace/)",
            color=MUTED,
            fontsize=11.0,
            fontweight=500,
            ha="left",
            va="center",
            zorder=3,
        )


def step_state(frame: int, active_start: int, active_end: int) -> str:
    if frame < active_start:
        return "pending"
    if frame <= active_end:
        return "active"
    return "done"


def phase_caption(frame: int) -> str:
    if frame <= 8:
        return "Step 1: Request arrives at gateway on POST /v1/chat/completions"
    if frame <= 17:
        return "Step 2: Input guardrail validates prompt rules and size limits (blue)"
    if frame <= 25:
        return "Step 3: Local model returns tool calls for policy evaluation"
    if frame <= 31:
        return "Step 4: Policy gate denies shell.exec (grey) and writes SQLite audit row"
    if frame <= 37:
        return "Step 4: Policy gate allows fs.read_file (blue) back to the model"
    if frame <= 43:
        return "Step 5: Output guardrail scans draft answer and blocks leaked secret"
    if frame <= 50:
        return "Step 5: Bounded retry loop sends feedback to model (retry 1 of 2, max 2)"
    if frame <= 55:
        return "Step 5: Regenerated answer passes output guardrail check (blue)"
    return "Complete: Clean answer returned with finish_reason stop"


def render_frame(frame: int, out_path: Path) -> None:
    fig = plt.figure(figsize=(FIG_W, FIG_H), dpi=DPI, facecolor=CANVAS)
    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    ax.set_xlim(0.0, FIG_W)
    ax.set_ylim(0.0, FIG_H)
    ax.set_aspect("equal")
    ax.axis("off")

    # Header
    ax.text(
        MARGIN_X,
        6.42,
        "QuarkKeep Guardrail and Retry Loop",
        color=INK,
        fontsize=25,
        fontweight=900,
        ha="left",
        va="top",
    )
    ax.text(
        MARGIN_X,
        5.84,
        "POST /v1/chat/completions  |  fail-closed policy gate and bounded retries",
        color=MUTED,
        fontsize=11.5,
        fontweight=500,
        ha="left",
        va="center",
    )

    # Top-right legend (aligned within right margin x=11.35)
    lx = 8.42
    draw_arrow(ax, (lx, 6.26), (lx + 0.40, 6.26), BLUE, lw=2.3, mutation_scale=12.0)
    ax.text(
        lx + 0.50,
        6.26,
        "Main path and allowed calls",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )
    draw_arrow(ax, (lx, 5.94), (lx + 0.40, 5.94), GREY, lw=2.0, mutation_scale=12.0)
    ax.text(
        lx + 0.50,
        5.94,
        "Denied calls and audit log",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )

    # Geometry of the 6 cards
    # Top row (y = 3.25..4.35, h = 1.10)
    gw = (0.65, 3.25, 2.15, 1.10)      # Card 1: Gateway
    ig = (3.35, 3.25, 2.15, 1.10)      # Card 2: Input Guardrail
    lm = (6.10, 3.25, 2.20, 1.10)      # Card 3: Local Model
    og = (8.95, 3.25, 2.40, 1.10)      # Card 4: Output Guardrail

    # Bottom row (y = 1.15..2.25, h = 1.10)
    audit = (0.65, 1.15, 4.55, 1.10)   # Light-canvas SQLite audit zone
    pg = (6.10, 1.15, 2.20, 1.10)      # Card 5: Policy Gate
    ca = (8.95, 1.15, 2.40, 1.10)      # Card 6: Clean Answer

    # Active highlight states
    gw_active = 2 <= frame <= 9
    ig_active = 10 <= frame <= 16
    lm_active = (17 <= frame <= 23) or (35 <= frame <= 39) or (48 <= frame <= 52)
    pg_active = 24 <= frame <= 36
    og_active = (40 <= frame <= 45) or (53 <= frame <= 56)
    ca_alpha = smoothstep(segment_progress(frame, 55, 60))

    # Inline status pills inside cards during key moments
    ig_pill = ("PROMPT OK", BLUE, CARD_TEXT) if frame >= 12 else None
    pg_pill: tuple[str, str, str] | None = None
    if 26 <= frame <= 31:
        pg_pill = ("DENY shell.exec", GREY, CARD_TEXT)
    elif frame >= 32:
        pg_pill = ("ALLOW fs.read_file", BLUE, CARD_TEXT)

    og_pill: tuple[str, str, str] | None = None
    if 41 <= frame <= 51:
        og_pill = ("BLOCKED", GREY, CARD_TEXT)
    elif frame >= 54:
        og_pill = ("OUTPUT OK", BLUE, CARD_TEXT)

    # Draw light-canvas Audit Log zone (left-bottom)
    draw_audit_zone(
        ax,
        *audit,
        show_deny=frame >= 29,
        show_allow=frame >= 35,
        deny_highlight=28 <= frame <= 33,
    )

    # Draw the 6 dark rounded cards
    draw_card(
        ax,
        *gw,
        "Gateway",
        "/v1/chat/completions",
        active=gw_active,
    )
    draw_card(
        ax,
        *ig,
        "Input Guardrail",
        "Prompt and size rules",
        active=ig_active,
        status_pill=ig_pill,
    )
    draw_card(
        ax,
        *lm,
        "Local Model",
        "llama.cpp, tool loop",
        active=lm_active,
    )
    draw_card(
        ax,
        *og,
        "Output Guardrail",
        "Secret scan, empty check",
        active=og_active,
        accent_color=GREY if (41 <= frame <= 45) else BLUE,
        status_pill=og_pill,
    )
    draw_card(
        ax,
        *pg,
        "Policy Gate",
        "YAML rules, fail-closed",
        active=pg_active,
        accent_color=GREY if (26 <= frame <= 31) else BLUE,
        status_pill=pg_pill,
    )

    # Card 6: Clean Answer (placeholder fades out as dark card fades in)
    draw_placeholder_card(
        ax,
        *ca,
        "Pending clean output",
        alpha=1.0 - ca_alpha,
    )
    if ca_alpha > 0.01:
        draw_card(
            ax,
            *ca,
            "Clean Answer",
            "Verified response",
            active=frame >= 57,
            accent_color=BLUE,
            status_pill=("finish_reason: stop", BLUE, CARD_TEXT),
            alpha=ca_alpha,
        )

    # --- Connectors and numbered steps (1 to 5) ---

    # Step 1: Incoming request arrow into Gateway
    s1_start = (1.725, 5.06)
    s1_end = (1.725, 4.38)
    s1_color = BLUE if frame >= 0 else INACTIVE_LINE
    ax.text(
        1.725,
        5.24,
        "POST /v1/chat/completions",
        color=INK if frame <= 8 else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=6,
    )
    draw_arrow(ax, s1_start, s1_end, color=s1_color, lw=2.4 if frame <= 8 else 2.0)
    draw_step_badge(ax, 1.34, 4.74, 1, state=step_state(frame, 0, 8))
    if 0 <= frame <= 6:
        draw_packet(ax, lerp_point(s1_start, s1_end, smoothstep(segment_progress(frame, 0, 6))), BLUE)

    # Step 2a: Gateway -> Input Guardrail
    s2a_start = (2.80, 3.80)
    s2a_end = (3.33, 3.80)
    s2_on = frame >= 8
    draw_arrow(
        ax,
        s2a_start,
        s2a_end,
        color=BLUE if s2_on else INACTIVE_LINE,
        lw=2.4 if (8 <= frame <= 17) else 2.0,
    )
    draw_step_badge(ax, 3.075, 4.14, 2, state=step_state(frame, 9, 17))
    if 8 <= frame <= 12:
        draw_packet(ax, lerp_point(s2a_start, s2a_end, smoothstep(segment_progress(frame, 8, 12))), BLUE)

    # Step 2b: Input Guardrail -> Local Model
    s2b_start = (5.50, 3.80)
    s2b_end = (6.08, 3.80)
    s2b_on = frame >= 13
    draw_arrow(
        ax,
        s2b_start,
        s2b_end,
        color=BLUE if s2b_on else INACTIVE_LINE,
        lw=2.4 if (13 <= frame <= 18) else 2.0,
    )
    ax.text(
        5.79,
        4.04,
        "PASS",
        color=BLUE if s2b_on else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=6,
    )
    if 13 <= frame <= 17:
        draw_packet(ax, lerp_point(s2b_start, s2b_end, smoothstep(segment_progress(frame, 13, 17))), BLUE)

    # Step 3: Local Model -> Policy Gate (tool_call)
    s3_start = (6.75, 3.25)
    s3_end = (6.75, 2.27)
    s3_on = frame >= 18
    draw_arrow(
        ax,
        s3_start,
        s3_end,
        color=BLUE if s3_on else INACTIVE_LINE,
        lw=2.4 if (18 <= frame <= 25) else 2.0,
    )
    draw_step_badge(ax, 6.40, 2.76, 3, state=step_state(frame, 18, 25))
    ax.text(
        6.16,
        2.76,
        "tool_call",
        color=INK if (18 <= frame <= 25) else MUTED,
        fontsize=11.0,
        fontweight=700 if (18 <= frame <= 25) else 500,
        ha="right",
        va="center",
        zorder=6,
    )
    if 18 <= frame <= 24:
        draw_packet(ax, lerp_point(s3_start, s3_end, smoothstep(segment_progress(frame, 18, 24))), BLUE)

    # Step 4a: Denied call (GREY) Policy Gate -> SQLite Audit Log
    s4d_start = (6.10, 1.70)
    s4d_end = (5.22, 1.70)
    s4d_on = frame >= 26
    draw_arrow(
        ax,
        s4d_start,
        s4d_end,
        color=GREY if s4d_on else INACTIVE_LINE,
        lw=2.4 if (26 <= frame <= 32) else 2.0,
    )
    ax.text(
        5.66,
        1.94,
        "DENY",
        color=GREY if s4d_on else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=6,
    )
    ax.text(
        5.66,
        1.46,
        "logged",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 26 <= frame <= 30:
        draw_packet(ax, lerp_point(s4d_start, s4d_end, smoothstep(segment_progress(frame, 26, 30))), GREY)

    # Step 4b: Allowed call (BLUE) Policy Gate -> Local Model
    s4a_start = (7.65, 2.25)
    s4a_end = (7.65, 3.23)
    s4a_on = frame >= 31
    draw_arrow(
        ax,
        s4a_start,
        s4a_end,
        color=BLUE if s4a_on else INACTIVE_LINE,
        lw=2.4 if (31 <= frame <= 37) else 2.0,
    )
    draw_step_badge(ax, 8.00, 2.76, 4, state=step_state(frame, 26, 37))
    ax.text(
        8.26,
        2.76,
        "ALLOW",
        color=BLUE if s4a_on else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=6,
    )
    if 31 <= frame <= 36:
        draw_packet(ax, lerp_point(s4a_start, s4a_end, smoothstep(segment_progress(frame, 31, 36))), BLUE)

    # Step 5a: Local Model -> Output Guardrail
    s5_start = (8.30, 3.80)
    s5_end = (8.93, 3.80)
    s5_on = frame >= 37
    draw_arrow(
        ax,
        s5_start,
        s5_end,
        color=BLUE if s5_on else INACTIVE_LINE,
        lw=2.4 if ((37 <= frame <= 42) or (50 <= frame <= 54)) else 2.0,
    )
    draw_step_badge(ax, 8.625, 4.14, 5, state=step_state(frame, 37, 56))
    if 37 <= frame <= 41:
        draw_packet(ax, lerp_point(s5_start, s5_end, smoothstep(segment_progress(frame, 37, 41))), BLUE)
    elif 50 <= frame <= 54:
        draw_packet(ax, lerp_point(s5_start, s5_end, smoothstep(segment_progress(frame, 50, 54))), BLUE)

    # Bounded Retry Loop: Output Guardrail -> Local Model (top rail y = 4.88)
    retry_pts = [
        (10.15, 4.35),
        (10.15, 4.88),
        (7.20, 4.88),
        (7.20, 4.38),
    ]
    retry_active = 43 <= frame <= 50
    retry_done = frame > 50
    retry_color = BLUE if retry_active else (GREY if retry_done else INACTIVE_LINE)
    draw_ortho_arrow(
        ax,
        retry_pts,
        color=retry_color,
        lw=2.4 if retry_active else 1.8,
        linestyle="--",
        zorder=5,
    )

    # Retry counter pill centered cleanly above the bounded retry rail
    pill_cx = 8.675
    pill_cy = 5.28
    pill_w = 2.48
    pill_h = 0.34
    if retry_active:
        p_bg = BLUE
        p_edge = BLUE
        p_fg = CARD_TEXT
        p_text = "retry 1 / 2  (max 2)"
    elif retry_done:
        p_bg = ZONE_BG
        p_edge = GREY
        p_fg = INK
        p_text = "retry 1 / 2  (max 2)"
    else:
        p_bg = ZONE_BG
        p_edge = ZONE_EDGE
        p_fg = MUTED
        p_text = "retry 0 / 2  (max 2)"

    ax.add_patch(
        FancyBboxPatch(
            (pill_cx - pill_w / 2.0, pill_cy - pill_h / 2.0),
            pill_w,
            pill_h,
            boxstyle="round,pad=0,rounding_size=0.14",
            facecolor=p_bg,
            edgecolor=p_edge,
            linewidth=1.8 if retry_active else 1.1,
            zorder=7,
        )
    )
    ax.text(
        pill_cx,
        pill_cy - 0.008,
        p_text,
        color=p_fg,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=8,
    )
    if retry_active:
        rt = smoothstep(segment_progress(frame, 43, 50))
        draw_packet(ax, sample_polyline(retry_pts, rt), BLUE)

    # Step 5b: Output Guardrail -> Clean Answer (PASS)
    s5p_start = (10.15, 3.25)
    s5p_end = (10.15, 2.27)
    s5p_on = frame >= 54
    draw_arrow(
        ax,
        s5p_start,
        s5p_end,
        color=BLUE if s5p_on else INACTIVE_LINE,
        lw=2.4 if frame >= 54 else 1.8,
    )
    ax.text(
        10.38,
        2.76,
        "PASS",
        color=BLUE if s5p_on else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=6,
    )
    if 54 <= frame <= 58:
        draw_packet(ax, lerp_point(s5p_start, s5p_end, smoothstep(segment_progress(frame, 54, 58))), BLUE)

    # Bottom progress track and live status narrative
    track_x = MARGIN_X
    track_w = FIG_W - 2.0 * MARGIN_X
    track_y = 0.84
    track_h = 0.06
    ax.add_patch(
        Rectangle(
            (track_x, track_y),
            track_w,
            track_h,
            facecolor=ZONE_EDGE,
            edgecolor="none",
            zorder=2,
        )
    )
    progress = (frame + 1) / float(TOTAL_FRAMES)
    ax.add_patch(
        Rectangle(
            (track_x, track_y),
            track_w * progress,
            track_h,
            facecolor=BLUE,
            edgecolor="none",
            zorder=3,
        )
    )

    ax.text(
        MARGIN_X,
        0.58,
        phase_caption(frame),
        color=INK,
        fontsize=11.5,
        fontweight=700,
        ha="left",
        va="center",
        zorder=4,
    )

    # Footer source line
    ax.text(
        MARGIN_X,
        0.24,
        "QuarkKeep Milestone 2  |  contracts/guardrails.yaml, contracts/default-policy.yaml (max_retries: 2)  |  2026-12-09",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="left",
        va="center",
        zorder=4,
    )

    fig.savefig(out_path, facecolor=CANVAS, dpi=DPI)
    plt.close(fig)


def encode_gif_with_ffmpeg(frames_dir: Path, gif_path: Path) -> None:
    palette_path = frames_dir / "palette.png"
    pattern = str(frames_dir / "frame_%03d.png")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-framerate",
            str(FPS),
            "-i",
            pattern,
            "-vf",
            "palettegen=max_colors=96:stats_mode=diff",
            str(palette_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-framerate",
            str(FPS),
            "-i",
            pattern,
            "-i",
            str(palette_path),
            "-lavfi",
            "paletteuse=dither=none",
            "-loop",
            "0",
            str(gif_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def encode_gif_with_pillow(frame_paths: list[Path], gif_path: Path) -> None:
    images = [Image.open(p).convert("P", palette=Image.ADAPTIVE, colors=96) for p in frame_paths]
    duration_ms = round(1000 / FPS)
    images[0].save(
        gif_path,
        save_all=True,
        append_images=images[1:],
        duration=duration_ms,
        loop=0,
        optimize=True,
    )


def encode_mp4_with_ffmpeg(frames_dir: Path, mp4_path: Path) -> None:
    pattern = str(frames_dir / "frame_%03d.png")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-framerate",
            str(FPS),
            "-i",
            pattern,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "18",
            "-movflags",
            "+faststart",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2:color=#f6f7f9",
            str(mp4_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    out_dir = repo_root / "docs" / "img"
    out_dir.mkdir(parents=True, exist_ok=True)
    gif_path = out_dir / "2026-12-09-quarkkeep-guardrail-loop.gif"
    mp4_path = out_dir / "2026-12-09-quarkkeep-guardrail-loop.mp4"

    ffmpeg_bin = shutil.which("ffmpeg")

    with tempfile.TemporaryDirectory(prefix="quarkkeep_anim_") as tmp:
        frames_dir = Path(tmp)
        frame_paths: list[Path] = []
        for idx in range(TOTAL_FRAMES):
            frame_path = frames_dir / f"frame_{idx:03d}.png"
            render_frame(idx, frame_path)
            frame_paths.append(frame_path)

        if ffmpeg_bin:
            encode_gif_with_ffmpeg(frames_dir, gif_path)
            encode_mp4_with_ffmpeg(frames_dir, mp4_path)
        else:
            encode_gif_with_pillow(frame_paths, gif_path)

    gif_kb = gif_path.stat().st_size / 1024.0
    print(f"Wrote {gif_path} ({gif_kb:.1f} KiB, {TOTAL_FRAMES} frames at {FPS} fps)")
    if mp4_path.exists():
        mp4_kb = mp4_path.stat().st_size / 1024.0
        print(f"Wrote {mp4_path} ({mp4_kb:.1f} KiB)")


if __name__ == "__main__":
    main()
