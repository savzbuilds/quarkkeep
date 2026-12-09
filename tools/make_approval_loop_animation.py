#!/usr/bin/env python3
"""Generate the QuarkKeep Milestone 3 human-in-the-loop approval flow animation.

Follows .github/skills/dynamic-diagram/SKILL.md and .github/skills/diagram-design/SKILL.md:
- 16:9 canvas, 12.0 by 6.75 inches at 100 dpi (1200 by 675 px)
- Light canvas (#f6f7f9), dark rounded cards (#0b0c0e, edge #1c2028)
- Electric blue (#4c6fff) exclusively for the main path, active steps, and approved execution
- Muted grey (#464d5b) for the rejected branch, secondary labels, and inactive paths
- Noto Sans typography, all labels at least 11 pt, card state machine (pending, active, done)
- Outputs a 5.5 second seamless loop at 12 fps (66 frames):
    docs/img/2026-12-09-quarkkeep-approval-loop.gif
    docs/img/2026-12-09-quarkkeep-approval-loop.mp4 (when ffmpeg is available)

Usage:
    uv run --with matplotlib --with pillow python3 tools/make_approval_loop_animation.py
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

# Neutral light-canvas zone and inactive connector helpers
ZONE_BG = "#edf0f5"
ZONE_EDGE = "#cfd6e1"
INACTIVE_LINE = "#c5cdd9"

# Canvas geometry (16:9, 1200 by 675 px)
FIG_W = 12.0
FIG_H = 6.75
DPI = 100
MARGIN_X = 0.65
CARD_RADIUS = 0.26

# Animation parameters: 66 frames at 12 fps = 5.50 s seamless loop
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


def step_state(frame: int, active_start: int, active_end: int) -> str:
    if frame < active_start:
        return "pending"
    if frame <= active_end:
        return "active"
    return "done"


def draw_card(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    name: str,
    role: str,
    state: str = "pending",
    accent_color: str = BLUE,
    status_pill: tuple[str, str, str] | None = None,
    title_size: float = 13.0,
) -> None:
    """Draw a dark rounded card using the 3-state machine: pending, active, done."""
    if state == "active":
        bg = CARD
        edge_color = accent_color
        edge_lw = 2.5
        title_color = CARD_TEXT
        role_color = GREY_VALUE
    elif state == "done":
        bg = CARD_BASELINE
        edge_color = CARD_EDGE
        edge_lw = 1.2
        title_color = GREY_VALUE
        role_color = CARD_MUTED
    else:
        bg = GREY
        edge_color = MUTED
        edge_lw = 1.0
        title_color = GREY_VALUE
        role_color = CARD_MUTED

    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle=f"round,pad=0,rounding_size={CARD_RADIUS}",
            facecolor=bg,
            edgecolor=edge_color,
            linewidth=edge_lw,
            zorder=3,
        )
    )

    cx = x + w / 2.0
    cy = y + h / 2.0
    if status_pill is not None:
        title_y = cy + 0.24
        role_y = cy - 0.01
    else:
        title_y = cy + 0.15
        role_y = cy - 0.16

    ax.text(
        cx,
        title_y,
        name,
        color=title_color,
        fontsize=title_size,
        fontweight=700,
        ha="center",
        va="center",
        zorder=4,
    )
    ax.text(
        cx,
        role_y,
        role,
        color=role_color,
        fontsize=11.0,
        fontweight=500,
        ha="center",
        va="center",
        zorder=4,
    )

    if status_pill is not None:
        pill_text, pill_bg, pill_fg = status_pill
        pw = min(w - 0.22, max(1.16, len(pill_text) * 0.092 + 0.26))
        ph = 0.27
        px = cx - pw / 2.0
        py = y + 0.11
        ax.add_patch(
            FancyBboxPatch(
                (px, py),
                pw,
                ph,
                boxstyle="round,pad=0,rounding_size=0.11",
                facecolor=pill_bg,
                edgecolor="none",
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
            zorder=5,
        )


def draw_step_badge(
    ax,
    cx: float,
    cy: float,
    number: int,
    state: str = "pending",
) -> None:
    """Draw a numbered step circle: blue when active, muted blue/grey when done, light when pending."""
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
            linewidth=1.6,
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
    if len(points) > 2:
        xs = [p[0] for p in points[:-1]]
        ys = [p[1] for p in points[:-1]]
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
    """Draw a crisp flat traveling packet dot along an active connector."""
    ax.add_patch(
        Circle(
            pos,
            radius=radius + 0.032,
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


def draw_audit_card(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    show_approved: bool,
    show_rejected: bool,
    state: str,
    highlight_color: str,
) -> None:
    """Draw the light-canvas SQLite tool_audit_log card showing appended outcomes."""
    if state == "active":
        edge = highlight_color
        lw = 2.4
    elif state == "done":
        edge = GREY
        lw = 1.4
    else:
        edge = ZONE_EDGE
        lw = 1.1

    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle=f"round,pad=0,rounding_size={CARD_RADIUS}",
            facecolor=ZONE_BG,
            edgecolor=edge,
            linewidth=lw,
            zorder=2,
        )
    )

    # Header bar inside audit card
    header_y = y + h - 0.26
    ax.text(
        x + 0.20,
        header_y,
        "SQLITE AUDIT LOG",
        color=INK if state == "active" else MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
        zorder=3,
    )
    ax.text(
        x + 1.80,
        header_y,
        "tool_audit_log (WAL)",
        color=MUTED,
        fontsize=11.0,
        fontweight=500,
        ha="left",
        va="center",
        zorder=3,
    )

    # Live counter chip in top-right of audit card
    row_count = int(show_approved) + int(show_rejected)
    chip_text = f"{row_count} / 2 rows"
    chip_w = 0.96
    chip_h = 0.26
    chip_x = x + w - chip_w - 0.18
    chip_y = header_y - chip_h / 2.0
    if row_count == 2 and state == "active":
        c_bg, c_fg = BLUE, CARD_TEXT
    elif row_count >= 1:
        c_bg, c_fg = GREY, CARD_TEXT
    else:
        c_bg, c_fg = ZONE_EDGE, MUTED
    ax.add_patch(
        FancyBboxPatch(
            (chip_x, chip_y),
            chip_w,
            chip_h,
            boxstyle="round,pad=0,rounding_size=0.10",
            facecolor=c_bg,
            edgecolor="none",
            zorder=3,
        )
    )
    ax.text(
        chip_x + chip_w / 2.0,
        header_y - 0.005,
        chip_text,
        color=c_fg,
        fontsize=11.0,
        fontweight=700,
        ha="center",
        va="center",
        zorder=4,
    )

    # Divider line under header
    ax.plot(
        [x + 0.18, x + w - 0.18],
        [y + h - 0.48, y + h - 0.48],
        color=ZONE_EDGE,
        linewidth=1.0,
        zorder=3,
    )

    if not show_approved and not show_rejected:
        ax.text(
            x + w / 2.0,
            y + (h - 0.48) / 2.0,
            "Waiting for operator decision outcomes",
            color=MUTED,
            fontsize=11.0,
            fontweight=500,
            ha="center",
            va="center",
            zorder=3,
        )
        return

    # Row 1: Approved outcome row (aligned with upper incoming arrow)
    row1_y = y + 1.07
    row1_h = 0.66
    if show_approved:
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.18, row1_y),
                w - 0.36,
                row1_h,
                boxstyle="round,pad=0,rounding_size=0.12",
                facecolor=CANVAS,
                edgecolor=BLUE if (state == "active" and highlight_color == BLUE) else ZONE_EDGE,
                linewidth=1.4 if (state == "active" and highlight_color == BLUE) else 1.0,
                zorder=3,
            )
        )
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.28, row1_y + 0.35),
                1.08,
                0.24,
                boxstyle="round,pad=0,rounding_size=0.08",
                facecolor=BLUE,
                edgecolor="none",
                zorder=4,
            )
        )
        ax.text(
            x + 0.82,
            row1_y + 0.465,
            "APPROVED",
            color=CARD_TEXT,
            fontsize=11.0,
            fontweight=700,
            ha="center",
            va="center",
            zorder=5,
        )
        ax.text(
            x + 1.48,
            row1_y + 0.47,
            "fs.write_file   /workspace/",
            color=INK,
            fontsize=11.0,
            fontweight=700,
            ha="left",
            va="center",
            zorder=5,
        )
        ax.text(
            x + 0.30,
            row1_y + 0.16,
            "executor ok  |  approved_by_operator",
            color=MUTED,
            fontsize=11.0,
            fontweight=500,
            ha="left",
            va="center",
            zorder=5,
        )

    # Row 2: Rejected outcome row (aligned with lower incoming arrow at y = 1.66)
    row2_y = y + 0.20
    row2_h = 0.68
    if show_rejected:
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.18, row2_y),
                w - 0.36,
                row2_h,
                boxstyle="round,pad=0,rounding_size=0.12",
                facecolor=CANVAS,
                edgecolor=GREY if state == "active" else ZONE_EDGE,
                linewidth=1.4 if state == "active" else 1.0,
                zorder=3,
            )
        )
        ax.add_patch(
            FancyBboxPatch(
                (x + 0.28, row2_y + 0.35),
                1.08,
                0.24,
                boxstyle="round,pad=0,rounding_size=0.08",
                facecolor=GREY,
                edgecolor="none",
                zorder=4,
            )
        )
        ax.text(
            x + 0.82,
            row2_y + 0.465,
            "REJECTED",
            color=CARD_TEXT,
            fontsize=11.0,
            fontweight=700,
            ha="center",
            va="center",
            zorder=5,
        )
        ax.text(
            x + 1.48,
            row2_y + 0.47,
            "fs.write_file   denied",
            color=INK if state == "active" else GREY,
            fontsize=11.0,
            fontweight=700,
            ha="left",
            va="center",
            zorder=5,
        )
        ax.text(
            x + 0.30,
            row2_y + 0.16,
            "rule: approve-workspace-write",
            color=MUTED,
            fontsize=11.0,
            fontweight=500,
            ha="left",
            va="center",
            zorder=5,
        )


def phase_caption(frame: int) -> str:
    if frame <= 8:
        return "Step 1: Model proposes tool call fs.write_file for /workspace/"
    if frame <= 17:
        return "Step 2: Policy gate returns require_approval, gateway refuses execution"
    if frame <= 26:
        return "Step 3: Durable ticket written to SQLite tool_approvals (WAL), status pending"
    if frame <= 35:
        return "Step 4: Operator reviews pending ticket over REST /v1/approvals"
    if frame <= 45:
        return "Step 5a: Approved call runs in /workspace sandbox, logged to tool_audit_log"
    if frame <= 55:
        return "Step 5b: Rejected call is denied, rule approve-workspace-write logged"
    return "Audit complete: Both outcomes appended in SQLite tool_audit_log (WAL)"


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
        6.44,
        "QuarkKeep Human-in-the-Loop Approval Flow",
        color=INK,
        fontsize=21.5,
        fontweight=900,
        ha="left",
        va="top",
    )
    ax.text(
        MARGIN_X,
        5.88,
        "Milestone 3  |  durable SQLite WAL tickets, REST operator review, sandboxed execution",
        color=MUTED,
        fontsize=11.5,
        fontweight=500,
        ha="left",
        va="center",
    )

    # Top-right legend (aligned inside right margin x = 11.35)
    lx = 8.48
    draw_arrow(ax, (lx, 6.28), (lx + 0.40, 6.28), BLUE, lw=2.3, mutation_scale=12.0)
    ax.text(
        lx + 0.50,
        6.28,
        "Main path and approved exec",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )
    draw_arrow(ax, (lx, 5.96), (lx + 0.40, 5.96), GREY, lw=2.0, mutation_scale=12.0)
    ax.text(
        lx + 0.50,
        5.96,
        "Rejected call and denial audit",
        color=MUTED,
        fontsize=11.0,
        fontweight=700,
        ha="left",
        va="center",
    )

    # Geometry: 4 cards on top row, 2 outcome cards + 1 light audit card on bottom row
    # Top row (y = 4.18..5.33, h = 1.15)
    c_model = (0.65, 4.18, 2.15, 1.15)      # Card 1: Local Model
    c_gate = (3.40, 4.18, 2.25, 1.15)       # Card 2: Policy Gate
    c_sqlite = (6.25, 4.18, 2.30, 1.15)     # Card 3: SQLite Approvals
    c_op = (9.15, 4.18, 2.20, 1.15)         # Card 4: Operator Review

    # Bottom row (y = 1.18..3.48, total h = 2.30)
    c_audit = (0.65, 1.18, 4.70, 2.30)      # Audit Log card (light card)
    c_approve = (6.12, 2.43, 2.88, 1.05)    # Card 5: Approved outcome
    c_reject = (6.12, 1.18, 2.88, 1.05)     # Card 6: Rejected outcome

    # Card state machine: pending -> active -> done
    model_state = step_state(frame, 0, 8)
    gate_state = step_state(frame, 9, 17)
    sqlite_state = step_state(frame, 18, 26)
    op_state = step_state(frame, 27, 35)
    approve_state = step_state(frame, 36, 45)
    reject_state = step_state(frame, 46, 55)

    show_approved = frame >= 44
    show_rejected = frame >= 54
    if frame >= 56:
        audit_state = "active"
        audit_hl = BLUE
    elif 44 <= frame <= 45:
        audit_state = "active"
        audit_hl = BLUE
    elif 54 <= frame <= 55:
        audit_state = "active"
        audit_hl = GREY
    elif frame > 45:
        audit_state = "done"
        audit_hl = GREY
    else:
        audit_state = "pending"
        audit_hl = ZONE_EDGE

    # Status pills inside dark cards (appear once each card becomes active, mute when done)
    model_pill = (
        ("fs.write_file", BLUE if model_state == "active" else CARD, CARD_TEXT if model_state == "active" else GREY_VALUE)
        if frame >= 0
        else None
    )
    gate_pill = (
        ("require_approval", BLUE if gate_state == "active" else CARD, CARD_TEXT if gate_state == "active" else GREY_VALUE)
        if frame >= 9
        else None
    )
    sqlite_pill: tuple[str, str, str] | None = None
    if frame >= 18:
        if frame < 36:
            sqlite_pill = (
                "status: pending",
                BLUE if sqlite_state == "active" else CARD,
                CARD_TEXT if sqlite_state == "active" else GREY_VALUE,
            )
        else:
            sqlite_pill = ("status: decided", CARD, GREY_VALUE)

    op_pill: tuple[str, str, str] | None = None
    if frame >= 27:
        op_pill = (
            "GET /v1/approvals",
            BLUE if op_state == "active" else CARD,
            CARD_TEXT if op_state == "active" else GREY_VALUE,
        )

    approve_pill: tuple[str, str, str] | None = None
    if frame >= 36:
        approve_pill = (
            "EXECUTED /workspace/",
            BLUE if approve_state == "active" else CARD,
            CARD_TEXT if approve_state == "active" else GREY_VALUE,
        )

    reject_pill: tuple[str, str, str] | None = None
    if frame >= 46:
        reject_pill = (
            "DENIED",
            GREY if reject_state == "active" else CARD,
            CARD_TEXT if reject_state == "active" else GREY_VALUE,
        )

    # Draw light SQLite Audit Log card
    draw_audit_card(
        ax,
        *c_audit,
        show_approved=show_approved,
        show_rejected=show_rejected,
        state=audit_state,
        highlight_color=audit_hl,
    )

    # Draw dark rounded cards
    draw_card(
        ax,
        *c_model,
        "Local Model",
        "Proposes tool call",
        state=model_state,
        accent_color=BLUE,
        status_pill=model_pill,
    )
    draw_card(
        ax,
        *c_gate,
        "Policy Gate",
        "Gateway refuses exec",
        state=gate_state,
        accent_color=BLUE,
        status_pill=gate_pill,
    )
    draw_card(
        ax,
        *c_sqlite,
        "SQLite Approvals",
        "tool_approvals (WAL)",
        state=sqlite_state,
        accent_color=BLUE,
        status_pill=sqlite_pill,
    )
    draw_card(
        ax,
        *c_op,
        "Operator Review",
        "REST /v1/approvals",
        state=op_state,
        accent_color=BLUE,
        status_pill=op_pill,
    )
    draw_card(
        ax,
        *c_approve,
        "Approved: Executor",
        "Sandboxed under /workspace",
        state=approve_state,
        accent_color=BLUE,
        status_pill=approve_pill,
    )
    draw_card(
        ax,
        *c_reject,
        "Rejected: Denied",
        "Rule: approve-workspace-write",
        state=reject_state,
        accent_color=GREY,
        status_pill=reject_pill,
    )

    # Step badges 1 to 5 on key card corners and outcome split
    draw_step_badge(ax, c_model[0] + 0.08, c_model[1] + c_model[3] - 0.02, 1, state=model_state)
    draw_step_badge(ax, c_gate[0] + 0.08, c_gate[1] + c_gate[3] - 0.02, 2, state=gate_state)
    draw_step_badge(ax, c_sqlite[0] + 0.08, c_sqlite[1] + c_sqlite[3] - 0.02, 3, state=sqlite_state)
    draw_step_badge(ax, c_op[0] + 0.08, c_op[1] + c_op[3] - 0.02, 4, state=op_state)
    draw_step_badge(ax, 10.48, 3.74, 5, state=step_state(frame, 36, 55))

    # --- Connectors and moving packets ---

    # Connector 1: Local Model -> Policy Gate
    e1_start = (2.80, 4.755)
    e1_end = (3.38, 4.755)
    e1_on = frame >= 3
    draw_arrow(
        ax,
        e1_start,
        e1_end,
        color=BLUE if e1_on else INACTIVE_LINE,
        lw=2.4 if (3 <= frame <= 9) else 2.0,
    )
    ax.text(
        3.09,
        5.04,
        "call",
        color=INK if (0 <= frame <= 9) else MUTED,
        fontsize=11.0,
        fontweight=700 if (0 <= frame <= 9) else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 3 <= frame <= 8:
        draw_packet(ax, lerp_point(e1_start, e1_end, smoothstep(segment_progress(frame, 3, 8))), BLUE)

    # Connector 2: Policy Gate -> SQLite Approvals
    e2_start = (5.65, 4.755)
    e2_end = (6.23, 4.755)
    e2_on = frame >= 13
    draw_arrow(
        ax,
        e2_start,
        e2_end,
        color=BLUE if e2_on else INACTIVE_LINE,
        lw=2.4 if (13 <= frame <= 18) else 2.0,
    )
    ax.text(
        5.94,
        5.04,
        "ticket",
        color=INK if (13 <= frame <= 18) else MUTED,
        fontsize=11.0,
        fontweight=700 if (13 <= frame <= 18) else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 13 <= frame <= 17:
        draw_packet(ax, lerp_point(e2_start, e2_end, smoothstep(segment_progress(frame, 13, 17))), BLUE)

    # Connector 3: SQLite Approvals -> Operator Review
    e3_start = (8.55, 4.755)
    e3_end = (9.13, 4.755)
    e3_on = frame >= 22
    draw_arrow(
        ax,
        e3_start,
        e3_end,
        color=BLUE if e3_on else INACTIVE_LINE,
        lw=2.4 if (22 <= frame <= 27) else 2.0,
    )
    ax.text(
        8.84,
        5.04,
        "REST",
        color=INK if (22 <= frame <= 27) else MUTED,
        fontsize=11.0,
        fontweight=700 if (22 <= frame <= 27) else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 22 <= frame <= 26:
        draw_packet(ax, lerp_point(e3_start, e3_end, smoothstep(segment_progress(frame, 22, 26))), BLUE)

    # Branch 5a (BLUE): Operator Review -> Approved: Executor
    b_app_pts = [
        (10.00, 4.18),
        (10.00, 2.955),
        (9.02, 2.955),
    ]
    b_app_on = frame >= 33
    b_app_hot = 33 <= frame <= 45
    draw_ortho_arrow(
        ax,
        b_app_pts,
        color=BLUE if b_app_on else INACTIVE_LINE,
        lw=2.5 if b_app_hot else 2.0,
    )
    ax.text(
        9.50,
        3.22,
        "/approve",
        color=BLUE if b_app_on else MUTED,
        fontsize=11.0,
        fontweight=700 if b_app_hot else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 33 <= frame <= 38:
        t = smoothstep(segment_progress(frame, 33, 38))
        draw_packet(ax, sample_polyline(b_app_pts, t), BLUE)

    # Branch 5b (GREY): Operator Review -> Rejected: Denied
    b_rej_pts = [
        (10.90, 4.18),
        (10.90, 1.705),
        (9.02, 1.705),
    ]
    b_rej_on = frame >= 45
    b_rej_hot = 45 <= frame <= 55
    draw_ortho_arrow(
        ax,
        b_rej_pts,
        color=GREY if b_rej_on else INACTIVE_LINE,
        lw=2.4 if b_rej_hot else 2.0,
    )
    ax.text(
        9.96,
        1.96,
        "/reject",
        color=GREY if b_rej_on else MUTED,
        fontsize=11.0,
        fontweight=700 if b_rej_hot else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 45 <= frame <= 49:
        t = smoothstep(segment_progress(frame, 45, 49))
        draw_packet(ax, sample_polyline(b_rej_pts, t), GREY)

    # Outcome 5a -> Audit Log (BLUE): Approved: Executor -> Row 1
    a_app_start = (6.12, 2.74)
    a_app_end = (5.37, 2.74)
    a_app_on = frame >= 40
    draw_arrow(
        ax,
        a_app_start,
        a_app_end,
        color=BLUE if a_app_on else INACTIVE_LINE,
        lw=2.4 if (40 <= frame <= 45) else 2.0,
    )
    ax.text(
        5.745,
        2.98,
        "result",
        color=BLUE if a_app_on else MUTED,
        fontsize=11.0,
        fontweight=700 if (40 <= frame <= 45) else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 40 <= frame <= 44:
        draw_packet(ax, lerp_point(a_app_start, a_app_end, smoothstep(segment_progress(frame, 40, 44))), BLUE)

    # Outcome 5b -> Audit Log (GREY): Rejected: Denied -> Row 2
    a_rej_start = (6.12, 1.71)
    a_rej_end = (5.37, 1.71)
    a_rej_on = frame >= 50
    draw_arrow(
        ax,
        a_rej_start,
        a_rej_end,
        color=GREY if a_rej_on else INACTIVE_LINE,
        lw=2.4 if (50 <= frame <= 55) else 2.0,
    )
    ax.text(
        5.745,
        1.96,
        "denial",
        color=GREY if a_rej_on else MUTED,
        fontsize=11.0,
        fontweight=700 if (50 <= frame <= 55) else 500,
        ha="center",
        va="center",
        zorder=6,
    )
    if 50 <= frame <= 54:
        draw_packet(ax, lerp_point(a_rej_start, a_rej_end, smoothstep(segment_progress(frame, 50, 54))), GREY)

    # Bottom progress track and numbered caption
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
        "QuarkKeep Milestone 3  |  contracts/approvals.schema.yaml, contracts/default-policy.yaml (SQLite WAL)  |  2026-12-09",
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
    gif_path = out_dir / "2026-12-09-quarkkeep-approval-loop.gif"
    mp4_path = out_dir / "2026-12-09-quarkkeep-approval-loop.mp4"

    ffmpeg_bin = shutil.which("ffmpeg")

    with tempfile.TemporaryDirectory(prefix="quarkkeep_approval_anim_") as tmp:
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
