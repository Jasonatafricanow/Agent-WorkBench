"""Owner Governance & Data Import Console: CSV batch reconciliation and Progressive Delegation profile admin."""
from __future__ import annotations

import json
from contextlib import closing

from .dashboard import _clean_display_name, _ctx, _local, _sheet_page, _spine_totals, _today, e
from .errors import InvalidOperation
from .executors import roster
from .imports import import_rows, rows_from_csv
from .owner_ui import _hidden, _post
from .panel_base import url_for
from .policy import GOVERNANCE_MODES, load_workspace_policy, set_workspace_policy
from .profiles import LEVELS, DelegationProfileAdmin
from .promotion import collect_evidence
from .storage import connect

GOVERNANCE_MODE_LABELS = {
    "solo": "Solo · 单人多设备（放开本机开发 + Auto-Reviewer + 老板一键签收）",
    "team": "Team · 小团队（按设备放开 + 默认 L3 + Auto-Reviewer）",
    "org": "Org · 多人强治理（工具白名单 + 默认 L2 + 严格分权）",
}

LEVEL_LABELS = {
    "human_executes": "L0 · 人类亲自执行 (human_executes)",
    "agent_prepares": "L1 · Agent 准备草稿 (agent_prepares)",
    "agent_supervised": "L2 · Agent 受监督执行 (agent_supervised)",
    "agent_bounded": "L3 · Agent 有界自主执行 (agent_bounded)",
    "agent_exception_only": "L4 · 仅异常上报 (agent_exception_only)",
}

DEFAULT_MAPPING = "案号=external_key,名称=title,官方期限=official_due_local,目标=goal"


def parse_mapping(raw: str | None) -> dict[str, str]:
    txt = (raw or "").strip()
    if not txt:
        txt = DEFAULT_MAPPING
    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
        except ValueError as exc:
            raise InvalidOperation("列名映射 JSON 格式不正确", field="mapping") from exc
        if not isinstance(obj, dict):
            raise InvalidOperation("列名映射必须是键值对", field="mapping")
        return {str(k).strip(): str(v).strip() for k, v in obj.items() if str(k).strip() and str(v).strip()}
    out: dict[str, str] = {}
    for pair in txt.replace("；", ",").replace(";", ",").replace("\n", ",").split(","):
        pair = pair.strip()
        if not pair:
            continue
        sep = "=" if "=" in pair else (":" if ":" in pair else None)
        if not sep:
            raise InvalidOperation(f"映射项需使用 源列名=目标字段 格式：{pair}", field="mapping")
        k, v = pair.split(sep, 1)
        if k.strip() and v.strip():
            out[k.strip()] = v.strip()
    return out


def parse_csv_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = []
    for item in raw.replace("，", ",").replace("\n", ",").split(","):
        s = item.strip()
        if s and s not in parts:
            parts.append(s)
    return parts


def run_import_csv_form(app, form: dict) -> str:
    source_name = (form.get("source_name") or "").strip()
    period = (form.get("period") or "").strip()
    csv_text = (form.get("csv_text") or "").strip()
    if not source_name or not period:
        raise InvalidOperation("请填写数据源名称与账期（如 2026-12）", field="source_name")
    if not csv_text:
        raise InvalidOperation("请粘贴 CSV 内容或选择本地 CSV 文件", field="csv_text")
    mapping = parse_mapping(form.get("mapping"))
    rows = rows_from_csv(csv_text, mapping)
    if not rows:
        raise InvalidOperation("未解析出有效数据行，请检查表头是否包含 external_key（或对应映射列）", field="csv_text")
    res = import_rows(app.db, actor=app.owner_actor, source_name=source_name, period=period, rows=rows, clock=app.clock)
    if res.get("duplicate"):
        return f"该批次内容与历史导入一致（{res['batch_id'][:12]}），未重复生成变更"
    return (f"导入完成：新增 {len(res['new'])} 项 · 未变 {res['unchanged']} 项 · "
            f"期限变动待确认 {len(res['due_changed'])} 项 · 表中消失待核 {len(res['missing'])} 项")


def run_publish_profile_form(app, form: dict) -> str:
    work_class = (form.get("work_class") or "").strip()
    max_level = (form.get("max_autonomy_level") or "").strip()
    allowed = parse_csv_list(form.get("allowed_actions"))
    reversible = parse_csv_list(form.get("reversible_actions"))
    review = parse_csv_list(form.get("review_actions"))
    conditions = parse_csv_list(form.get("approval_conditions"))
    min_succ_raw = (form.get("min_verified_successes") or "").strip()
    promo: dict = {}
    if min_succ_raw:
        if not min_succ_raw.isdigit() or int(min_succ_raw) < 1:
            raise InvalidOperation("晋级最少验收成功次数需为正整数", field="min_verified_successes")
        promo["min_verified_successes"] = int(min_succ_raw)
        try:
            promo["min_acceptance_ratio"] = float(form.get("min_acceptance_ratio") or "0.9")
            promo["max_rework_ratio"] = float(form.get("max_rework_ratio") or "0.1")
            promo["max_policy_violations"] = int(form.get("max_policy_violations") or "0")
        except ValueError as exc:
            raise InvalidOperation("晋级比例/违规上限数值格式不正确", field="min_acceptance_ratio") from exc
    auto_promo = form.get("auto_promotion_enabled") == "1"
    res = DelegationProfileAdmin(app.db, clock=app.clock).publish(
        owner=app.owner_actor,
        work_class=work_class,
        max_autonomy_level=max_level,
        allowed_actions=allowed,
        reversible_actions=reversible,
        review_actions=review,
        approval_conditions=conditions,
        promotion_policy=promo,
        auto_promotion_enabled=auto_promo,
    )
    narrowed = len(res.get("delegations_updated") or [])
    extra = f"（已自动收窄/重算 {narrowed} 项在途任务委托）" if narrowed else ""
    return f"已发布委托策略 {res['work_class']} v{res['version']}{extra}"


def run_governance_mode_form(app, form: dict) -> str:
    mode = (form.get("governance_mode") or "").strip().lower()
    rp_update: dict = {}
    default_model = (form.get("default_model") or "").strip()
    if default_model:
        rp_update["default_model"] = default_model
    max_rework_raw = (form.get("max_rework_rounds") or "").strip()
    if max_rework_raw:
        if not max_rework_raw.isdigit():
            raise InvalidOperation("自动返工上限必须是 0~10 的整数", field="max_rework_rounds")
        rp_update["max_rework_rounds"] = int(max_rework_raw)
    kinds_raw = (form.get("auto_review_kinds") or "").strip()
    if "auto_review_kinds" in form:
        rp_update["auto_review_kinds"] = parse_csv_list(kinds_raw)
    pol = set_workspace_policy(
        app.db,
        app.owner_actor.workspace_id,
        governance_mode=mode or None,
        review_policy=rp_update or None,
    )
    return f"已更新治理模式为 {pol.governance_mode}（Auto-Reviewer：{pol.review_policy.default_model}，返工上限 {pol.review_policy.max_rework_rounds} 次）"


def render(database: str, owner, now: str, csrf: str, notice: str = "") -> str:
    tz, names = _ctx(owner, database)
    default_period = _today(now, tz).strftime("%Y-%m")
    ws = owner.workspace_id
    with closing(connect(database)) as conn:
        ws_policy = load_workspace_policy(conn, ws)
        batches = [dict(r) for r in conn.execute(
            """SELECT id, source_name, period, summary_json, created_at
               FROM import_batches WHERE workspace_id=? ORDER BY created_at DESC LIMIT 15""",
            (ws,)).fetchall()]
        profiles = [dict(r) for r in conn.execute(
            """SELECT * FROM delegation_profiles
               WHERE workspace_id=? AND status='active' ORDER BY work_class""",
            (ws,)).fetchall()]
        agents = roster(conn, ws)
        evidence_rows = []
        for p in profiles:
            for pid, pname in agents:
                ev = collect_evidence(conn, ws, p["work_class"], pid)
                if ev.completed_runs > 0 or ev.policy_violations > 0:
                    evidence_rows.append({
                        "work_class": p["work_class"],
                        "executor_name": _clean_display_name(pname),
                        "runs": ev.completed_runs,
                        "successes": ev.verified_successes,
                        "no_rework": ev.accepted_without_rework,
                        "rework": ev.rework_count,
                        "violations": ev.policy_violations,
                    })

    # 1. CSV Import section
    file_helper = (
        "<script>"
        "function wbLoadCsv(inp){var f=inp.files&&inp.files[0];if(!f)return;"
        "var r=new FileReader();r.onload=function(e){document.getElementById('wb-csv-box').value=e.target.result||''};"
        "r.readAsText(f,'UTF-8');}"
        "</script>"
    )
    import_inner = (
        "<div style='display:flex;gap:8px;flex-wrap:wrap;width:100%'>"
        "<input type=text name=source_name value='官方期限表' placeholder='数据源名称（如 专利期限表）' required maxlength=80>"
        f"<input type=text name=period value='{e(default_period)}' placeholder='账期（如 2026-12）' required maxlength=40>"
        f"<input type=text name=mapping value='{e(DEFAULT_MAPPING)}' style='flex:1;min-width:260px' placeholder='列名映射（源列=目标列）' maxlength=400>"
        "<label class=meta style='align-self:center'>读取本地 CSV：<input type=file accept='.csv,.txt' onchange='wbLoadCsv(this)'></label>"
        "</div>"
        "<textarea id=wb-csv-box name=csv_text rows=6 style='width:100%;font-family:monospace' "
        "placeholder='案号,名称,官方期限,目标&#10;CASE-2026-01,商标续展审查,2026-12-20,核对主体资格证明' required></textarea>"
        "<div style='display:flex;justify-content:space-between;align-items:center;width:100%;flex-wrap:wrap;gap:8px'>"
        "<span class=meta>对账规则：新案号自动进收件箱；官方期限变化绝不静默覆盖，生成待主人一键确认单；旧案号消失生成结案核对单。</span>"
        "<button class=primary>执行 CSV 对账导入</button></div>"
    )
    import_card = f"<section class=owner style='margin-bottom:14px'><h2>📥 业务表 CSV 批量导入与差异对账</h2>{_post(csrf, '/governance', import_inner, action='import_csv')}{file_helper}</section>"

    def batch_row(b):
        try:
            s = json.loads(b.get("summary_json") or "{}")
        except ValueError:
            s = {}
        return (f"<tr><td>{_local(b['created_at'], tz)}</td><td><b>{e(b['source_name'])}</b></td><td>{e(b['period'])}</td>"
                f"<td>新增 {len(s.get('new') or [])} · 未变 {s.get('unchanged', 0)} · "
                f"期限变动 {len(s.get('due_changed') or [])} · 消失待核 {len(s.get('missing') or [])}</td></tr>")

    batch_html = (
        f"<div class=table-scroll><table><tr><th>导入时间</th><th>数据源</th><th>账期</th><th>对账结果</th></tr>{''.join(batch_row(b) for b in batches)}</table></div>"
        if batches else "<p class=empty>暂无 CSV 导入记录</p>"
    )

    # 2. Delegation Profile Admin section
    lvl_opts = "".join(
        f"<option value='{k}'{' selected' if k == 'agent_supervised' else ''}>{e(lbl)}</option>"
        for k, lbl in LEVEL_LABELS.items()
    )
    prof_inner = (
        "<div style='display:flex;gap:8px;flex-wrap:wrap;width:100%'>"
        "<input type=text name=work_class placeholder='工作类别 work_class（如 agent-reports / code-delivery）' required maxlength=80 style='min-width:240px'>"
        f"<select name=max_autonomy_level aria-label='最高自主级别'>{lvl_opts}</select>"
        "<input type=text name=allowed_actions placeholder='允许动作（逗号分隔，可空）' maxlength=400 style='flex:1;min-width:200px'>"
        "</div>"
        "<div style='display:flex;gap:8px;flex-wrap:wrap;width:100%'>"
        "<input type=text name=reversible_actions placeholder='可逆动作（须在允许动作内，可空）' maxlength=300 style='flex:1'>"
        "<input type=text name=review_actions placeholder='必审动作（须在允许动作内，可空）' maxlength=300 style='flex:1'>"
        "<input type=text name=approval_conditions placeholder='强制审批触发条件（如 new_recipient,prod_deploy）' maxlength=300 style='flex:1'>"
        "</div>"
        "<div style='display:flex;gap:8px;flex-wrap:wrap;align-items:center;width:100%'>"
        "<span class=meta>晋级门槛（可选）：</span>"
        "<input type=number name=min_verified_successes min=1 max=200 placeholder='最少验收成功次数（如 5）' style='width:180px'>"
        "<input type=text name=min_acceptance_ratio value='0.9' placeholder='最低一次通过率 0~1' style='width:140px'>"
        "<input type=text name=max_rework_ratio value='0.1' placeholder='最高返工率 0~1' style='width:140px'>"
        "<input type=number name=max_policy_violations min=0 max=20 value=0 placeholder='允许违规数' style='width:110px'>"
        "<label class=meta><input type=checkbox name=auto_promotion_enabled value=1> 达标后自动晋级（否则发待审建议）</label>"
        "<button class=primary>发布 / 更新策略版本</button>"
        "</div>"
    )
    review_btn = (
        f"<form method=post action='{e(url_for('/owner/ops'))}' class=inline-act style='margin-top:8px'>"
        f"{_hidden(csrf, '/governance', action='run_promotion_review')}"
        "<button>🔍 立即扫描在途委托晋级证据</button></form>"
    )
    prof_form_card = (
        f"<section class=owner style='margin-bottom:14px'><h2>🛡️ 渐进式委托策略管理（Owner-Only）</h2>"
        f"{_post(csrf, '/governance', prof_inner, action='publish_profile')}{review_btn}</section>"
    )

    def prof_row(p):
        allowed = ", ".join(json.loads(p["allowed_actions_json"] or "[]")) or "（仅进度/交付物汇报）"
        conds = ", ".join(json.loads(p["mandatory_approval_conditions_json"] or "[]")) or "—"
        pol = json.loads(p["promotion_policy_json"] or "{}")
        pol_txt = (f"成功≥{pol['min_verified_successes']} · 通过率≥{pol.get('min_acceptance_ratio', 1.0)} · "
                   f"{'⚡自动晋级' if p['auto_promotion_enabled'] else '人工确认晋级'}"
                   if "min_verified_successes" in pol else "未设自动晋级")
        return (f"<tr><td><b>{e(p['work_class'])}</b> <span class=tag>v{p['version']}</span></td>"
                f"<td>{e(LEVEL_LABELS.get(p['max_autonomy_level'], p['max_autonomy_level']))}</td>"
                f"<td>{e(allowed)}</td><td>{e(conds)}</td><td>{e(pol_txt)}</td></tr>")

    prof_table = (
        f"<div class=table-scroll><table><tr><th>工作类别</th><th>自主权上限</th><th>允许动作</th><th>强制审批条件</th><th>晋级门槛</th></tr>"
        f"{''.join(prof_row(p) for p in profiles)}</table></div>"
        if profiles else "<p class=empty>暂无生效委托策略</p>"
    )

    ev_table = (
        "<div class=table-scroll><table><tr><th>工作类别</th><th>Agent</th><th class=num>已提交交付</th><th class=num>已验收通过</th>"
        "<th class=num>一次通过</th><th class=num>返工次数</th><th class=num>越权/撤回</th></tr>" +
        "".join(
            f"<tr><td>{e(r['work_class'])}</td><td>{e(r['executor_name'])}</td>"
            f"<td class=num>{r['runs']}</td><td class=num>{r['successes']}</td>"
            f"<td class=num>{r['no_rework']}</td><td class=num>{r['rework']}</td><td class=num>{r['violations']}</td></tr>"
            for r in evidence_rows
        ) + "</table></div>"
        if evidence_rows else "<p class=empty>暂无已提交交付物的晋级统计样本</p>"
    )

    mode_opts = "".join(
        f"<option value='{m}'{' selected' if ws_policy.governance_mode == m else ''}>{e(GOVERNANCE_MODE_LABELS[m])}</option>"
        for m in GOVERNANCE_MODES
    )
    rp = ws_policy.review_policy
    mode_inner = (
        "<div style='display:flex;gap:8px;flex-wrap:wrap;width:100%'>"
        f"<select name=governance_mode aria-label='治理模式' style='min-width:280px'>{mode_opts}</select>"
        f"<input type=text name=default_model value='{e(rp.default_model)}' placeholder='审单模型（默认 gemini-4-carbon-medium）' style='min-width:220px'>"
        f"<input type=number name=max_rework_rounds min=0 max=10 value='{rp.max_rework_rounds}' style='width:120px' aria-label='返工上限'>"
        f"<input type=text name=auto_review_kinds value='{e(','.join(sorted(rp.auto_review_kinds)))}' placeholder='自动审单类型（如 code,deploy）' style='min-width:160px'>"
        "<button class=primary>保存治理模式与审核策略</button>"
        "</div>"
        f"<div class=meta style='margin-top:4px'>当前生效：mode=<b>{e(ws_policy.governance_mode)}</b> · "
        f"CLI 放开={'允许' if ws_policy.allow_full_access_cli else '受限'} · "
        f"默认自主级={e(ws_policy.default_autonomy_level)} · "
        f"老板最终签收=<b>强制保留（永不跳过）</b></div>"
    )
    mode_card = (
        f"<section class=owner style='margin-bottom:14px'><h2>⚙️ 工作区治理模式与 Auto-Reviewer 策略（ADR-0006）</h2>"
        f"{_post(csrf, '/governance', mode_inner, action='set_governance_mode')}</section>"
    )

    body = (
        f"{notice}{mode_card}{import_card}{prof_form_card}"
        f"<div class=grid>"
        f"<section><h2>生效中的委托策略（{len(profiles)}）</h2>{prof_table}</section>"
        f"<section><h2>Agent 实绩与晋级证据</h2>{ev_table}</section>"
        f"</div>"
        f"<section style='margin-top:14px'><h2>最近 CSV 导入对账批次</h2>{batch_html}</section>"
    )
    totals = _spine_totals([
        ("生效策略", len(profiles), ""),
        ("实绩样本", len(evidence_rows), ""),
        ("导入批次", len(batches), ""),
    ])
    return _sheet_page("导入与委托治理", "governance", body, now, tz,
                       dek="官方期限对账 · 渐进式委托边界（不对模型开放写权限）", owner=True, spine_extra=totals)
