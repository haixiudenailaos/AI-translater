"""Book-scoped request history shared by the editor and queue."""

from __future__ import annotations

import tkinter as tk
from decimal import Decimal, DecimalException
from tkinter import messagebox, simpledialog, ttk

from ..application.usage_ledger import LedgerError
from ..domain.pricing import cost_to_units, normalize_currency, parse_price, units_to_cost


def amount_units(text: str) -> int:
    value = Decimal(text)
    if not value.is_finite() or value < 0 or value > Decimal("9223372.036854775807"):
        raise ValueError("请输入 0 至 9223372.036854775807 之间的金额。")
    units = cost_to_units(value)
    if units_to_cost(units) != value:
        raise ValueError("金额最多支持 12 位小数。")
    return units


def image_estimate(config, ocr: int, generate: int) -> str:
    try:
        api = config.get_api_config(load_secret=False)
        currency = normalize_currency(api.get("price_currency"))
        total = Decimal(0)
        for count, key in [(ocr, "image_ocr_price"), (generate, "image_generation_price")]:
            if count:
                total += count * parse_price(api.get(key), field=key)
        return f"按固定单价预计 {total:f} {currency}（未扣除缓存和无字图，不含重试）。"
    except (AttributeError, TypeError, ValueError, DecimalException):
        return "固定单价或币种不完整，费用未知。"


def image_batch_estimate(config, paths, smart: bool) -> str:
    from ..application.image_workflow import load_image_mappings

    try:
        count = sum(len(load_image_mappings(p)) for p in paths if p)
    except (OSError, ValueError):
        return "无法读取全部图片清单，费用未知。"
    return (
        f"共 {count} 个图片引用，最多检测 {count if smart else 0} 次、生成 {count} 次。\n"
        + image_estimate(config, count if smart else 0, count)
    )


def show_usage(parent, ledger, book_id, config):
    if ledger is None or not book_id:
        messagebox.showwarning(
            "请求明细", "请打开书籍或先启动队列任务，并检查账本目录。", parent=parent
        )
        return None
    win = tk.Toplevel(parent)
    win.title(f"请求明细与预算 · {book_id[:12]}")
    win.geometry("1080x540")
    summary = tk.StringVar(master=win)
    ttk.Label(win, textvariable=summary, wraplength=950).pack(anchor="w", padx=10, pady=8)
    panel = ttk.Frame(win)
    panel.pack(fill="both", expand=True, padx=10)
    headings = (
        "时间 UTC",
        "入口",
        "功能",
        "模型",
        "状态",
        "币种",
        "费用",
        "保留",
        "输入",
        "缓存",
        "输出",
        "张数",
        "尝试",
        "请求 ID",
        "价格版本",
        "计量依据",
    )
    table = ttk.Treeview(panel, columns=headings, show="headings", selectmode="browse")
    for i, col in enumerate(headings):
        table.heading(col, text=col)
        table.column(col, width=165 if i in (0, 2, 3, 13, 14, 15) else 85, stretch=False)
    vertical = ttk.Scrollbar(panel, orient="vertical", command=table.yview)
    horizontal = ttk.Scrollbar(panel, orient="horizontal", command=table.xview)
    vertical.pack(side="right", fill="y")
    horizontal.pack(side="bottom", fill="x")
    table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    table.pack(fill="both", expand=True)
    controls = ttk.Frame(win, padding=8)
    controls.pack(fill="x")
    pending = tk.BooleanVar(master=win)
    page = 0
    records = {}
    labels = {
        "reserved": "保留",
        "sent": "已发送",
        "unknown": "待核",
        "estimated": "估算",
        "metered": "已计量",
        "released": "已释放",
    }

    def refresh(delta=0):
        nonlocal page
        try:
            rows = ledger.list_attempts(book_id)
            sums = ledger.summary(book_id)
            if pending.get():
                rows = [a for a in rows if a.state in ("reserved", "sent", "unknown", "estimated")]
            pages = max(1, (len(rows) + 99) // 100)
            page = max(0, min(page + delta, pages - 1))
            totals = "   ".join(
                f"{s.currency} 已记 {Decimal(s.spent_units)/10**12:f}，待核/保留 {units_to_cost(s.held_units):f}"
                for s in sums
            )
            summary.set(
                f"{totals or '暂无费用'}    共 {len(rows)} 条 · 第 {page+1}/{pages} 页。仅凭服务商账单核销待核项。"
            )
            table.delete(*table.get_children())
            records.clear()
            for a in rows[::-1][page * 100 : page * 100 + 100]:
                records[a.attempt_id] = a
                values = (
                    a.started_utc,
                    a.origin,
                    a.feature,
                    a.model_id,
                    labels.get(a.state, a.state),
                    a.currency,
                    "未知" if a.cost_units is None else f"{units_to_cost(a.cost_units):f}",
                    f"{units_to_cost(a.reserved_units):f}"
                    if a.state in ("reserved", "sent", "unknown")
                    else "0",
                    a.input_tokens,
                    a.cached_tokens,
                    a.output_tokens,
                    a.image_units,
                    a.attempt_no,
                    a.logical_request_id,
                    a.price_id,
                    a.meter_source,
                )
                table.insert(
                    "",
                    "end",
                    iid=a.attempt_id,
                    values=tuple("—" if v is None else v for v in values),
                )
        except LedgerError as exc:
            messagebox.showerror("读取账本失败", str(exc), parent=win)

    def update(reconcile=False):
        try:
            if reconcile:
                a = records.get(next(iter(table.selection()), ""))
                if not a or a.state not in ("unknown", "estimated") or a.currency == "UNKNOWN":
                    messagebox.showinfo(
                        "对账",
                        "请选择币种已知的待核或估算项。发送中和保留中的请求不能核销。",
                        parent=win,
                    )
                    return
                currency = a.currency
                prompt = f"请求 {a.logical_request_id}，第 {a.attempt_no} 次。请按账单输入实际金额，确认未收费才填 0。"
            else:
                currency = normalize_currency(
                    config.get_api_config(load_secret=False).get("price_currency") or "CNY"
                )
                policy = ledger.get_budget(book_id, currency)
                prompt = f"当前上限 {units_to_cost(policy.limit_units) if policy and policy.enabled else '未设置'}。请输入新上限，模式沿用设置页。保存后在队列点开始/恢复。"
            raw = simpledialog.askstring(f"本书 · {currency}", prompt, parent=win)
            if raw is None:
                return
            units = amount_units(raw)
            if reconcile:
                if not messagebox.askyesno(
                    "确认核销",
                    f"将本次请求结算为 {units_to_cost(units):f} {currency}，释放其保留。确认已核实账单？",
                    parent=win,
                ):
                    return
                ledger.finalize(
                    a.attempt_id,
                    state="metered",
                    meter_source="manual_invoice",
                    cost_units=units,
                    expected_state=a.state,
                )
            else:
                ledger.set_budget(
                    book_id,
                    currency,
                    units,
                    mode=config.get_app_config().get("budget_control_mode", "off"),
                    expected_revision=policy.policy_revision if policy else 0,
                )
            refresh()
        except (LedgerError, ValueError, DecimalException) as exc:
            messagebox.showerror("未保存", str(exc), parent=win)

    ttk.Checkbutton(controls, text="只看待核、保留和估算", variable=pending, command=refresh).pack(
        side="left"
    )
    for title, fn in (
        ("上一页", lambda: refresh(-1)),
        ("下一页", lambda: refresh(1)),
        ("刷新", refresh),
        ("按账单核销", lambda: update(True)),
        ("调整预算", update),
    ):
        ttk.Button(controls, text=title, command=fn).pack(side="left", padx=4)
    refresh()
    return win
