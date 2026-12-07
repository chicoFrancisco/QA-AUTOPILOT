import base64
import datetime
import hashlib
import html
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_FILE = sys.argv[1] if len(sys.argv) > 1 else "test_plan.json"
CASE_ID_RE = re.compile(r"CT-\d{3,}")
EVIDENCE_NAME_RE = re.compile(r"CT-\d{3,}(?:_passo_\d+)?_evidencia_\d+\.(?:png|jpe?g|gif|webp)", re.I)
VALID_PR_STATUS = {"implementado", "parcial", "nao_encontrado"}


def _plan_error(message):
    raise ValueError(f"Plano de testes inválido: {message}")


def validate_plan(plan):
    """Valida o contrato mínimo do JSON antes de criar arquivos ou abrir o servidor."""
    if not isinstance(plan, dict):
        _plan_error("a raiz deve ser um objeto JSON.")
    for field in ("ticket", "feature_name"):
        if not isinstance(plan.get(field), str) or not plan[field].strip():
            _plan_error(f"'{field}' é obrigatório e deve ser texto não vazio.")
    if "ticket_keys" in plan and (
        not isinstance(plan["ticket_keys"], list)
        or any(not isinstance(key, str) or not key.strip() for key in plan["ticket_keys"])
    ):
        _plan_error("'ticket_keys' deve ser uma lista de chaves Jira não vazias.")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        _plan_error("'cases' deve conter ao menos um caso de teste.")
    case_ids = set()
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            _plan_error(f"caso {index} deve ser um objeto.")
        cid = case.get("id")
        if not isinstance(cid, str) or not CASE_ID_RE.fullmatch(cid):
            _plan_error(f"caso {index}: 'id' deve seguir o formato CT-001.")
        if cid in case_ids:
            _plan_error(f"ID de caso duplicado: {cid}.")
        case_ids.add(cid)
        for field in ("title", "objective", "preconditions", "expected"):
            if not isinstance(case.get(field), str) or not case[field].strip():
                _plan_error(f"{cid}: '{field}' é obrigatório e deve ser texto não vazio.")
        steps = case.get("steps")
        if not isinstance(steps, list) or not steps:
            _plan_error(f"{cid}: 'steps' deve conter ao menos um passo.")
        for position, step in enumerate(steps, 1):
            if isinstance(step, dict):
                action, expected = step.get("action", ""), step.get("expected", "")
            else:
                match = re.match(
                    r"^(.*?)\s*[—–-]\s*Dado:\s*(.*?)\s*(?:→|->)\s*Esperado:\s*(.*)$",
                    re.sub(r"^\d+\.\s*", "", str(step)).strip(),
                )
                action, expected = (match.group(1), match.group(3)) if match else ("", "")
            if not str(action).strip() or not str(expected).strip() or str(expected).strip() == "—":
                _plan_error(f"{cid}, passo {position}: ação e resultado esperado são obrigatórios.")
        if "covers" in case and not isinstance(case["covers"], list):
            _plan_error(f"{cid}: 'covers' deve ser uma lista.")
    requirements = plan.get("requirements", [])
    if not isinstance(requirements, list):
        _plan_error("'requirements' deve ser uma lista.")
    req_ids = set()
    for index, requirement in enumerate(requirements, 1):
        if not isinstance(requirement, dict):
            _plan_error(f"requisito {index} deve ser um objeto.")
        rid = requirement.get("id")
        if not isinstance(rid, str) or not rid.strip() or rid in req_ids:
            _plan_error(f"requisito {index}: 'id' deve ser único e não vazio.")
        req_ids.add(rid)
        if not isinstance(requirement.get("text"), str) or not requirement["text"].strip():
            _plan_error(f"{rid}: 'text' é obrigatório.")
        status = requirement.get("pr_status", "")
        if status and status not in VALID_PR_STATUS:
            _plan_error(f"{rid}: 'pr_status' inválido.")
    for case in cases:
        unknown = [str(r) for r in case.get("covers", []) if str(r) not in req_ids]
        if unknown:
            _plan_error(f"{case['id']}: cobre requisito(s) inexistente(s): {', '.join(unknown)}.")


try:
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        PLAN_DATA = json.load(f)
    validate_plan(PLAN_DATA)
except (OSError, json.JSONDecodeError, ValueError) as e:
    print(e, file=sys.stderr)
    sys.exit(2)

try:
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError:
    print("Dependência ausente: instale Playwright com 'python3 -m pip install playwright'.", file=sys.stderr)
    sys.exit(2)

# --- Persistência -----------------------------------------------------------
# Tudo (plano, estado, prints) fica numa pasta durável, fora de /tmp, para
# sobreviver a fechar o Runner ou reiniciar o computador.
# Padrão: ~/qa-evidencias  (troque com a variável QA_RUNNER_DATA_DIR).
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("QA_RUNNER_DATA_DIR", "~/qa-evidencias")))
SAFE_TICKET = re.sub(r"[^A-Za-z0-9._-]+", "_", PLAN_DATA["ticket"]).strip("_") or "plano"
# Chaves Jira individuais (o campo "ticket" pode vir como "ST-1 ST-2 ST-3", "ST-1, ST-2" ou "ST-1-ST-2").
# O plano pode trazer "ticket_keys" explícito; senão extraímos do campo "ticket".
TICKET_KEYS = list(dict.fromkeys(
    [str(k).strip() for k in PLAN_DATA.get("ticket_keys", []) if str(k).strip()]
    or re.findall(r"[A-Za-z][A-Za-z0-9]+-\d+", PLAN_DATA["ticket"])
))
VALID_STATUS = {"NOT_RUN", "PASS", "FAIL", "BLOCKED"}
OUT_DIR = os.path.join(DATA_DIR, f"evidencias-{SAFE_TICKET}")
STATE_FILE = os.path.join(DATA_DIR, f"estado-{SAFE_TICKET}.json")
PLAN_COPY = os.path.join(DATA_DIR, f"plano-{SAFE_TICKET}.json")
EDITS_FILE = os.path.join(DATA_DIR, f"edicoes-{SAFE_TICKET}.json")  # edições manuais do QA sobre o plano gerado
os.makedirs(OUT_DIR, exist_ok=True)
SAVE_LOCK = threading.RLock()  # protege STATE/arquivos (threads HTTP + thread do Playwright)
ORPHAN_CASES = {}  # estado salvo de casos que não existem mais no plano atual (preservado no arquivo)
_IMG_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def _data_url_from_file(fname):
    if not EVIDENCE_NAME_RE.fullmatch(fname):
        raise ValueError("Nome de evidência inválido.")
    fpath = os.path.join(OUT_DIR, fname)
    ext = fname.rsplit(".", 1)[-1].lower()
    with open(fpath, "rb") as fh:
        return f"data:{_IMG_MIME.get(ext, 'image/png')};base64," + base64.b64encode(fh.read()).decode("ascii")


def _normalize_step(val):
    if val is None or val == "":
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (ValueError, TypeError):
        return None


def _validate_evidence_step(case, value):
    """Aceita ausência de passo; para valores informados, exige um passo existente."""
    if value is None or value == "":
        return None
    step = _normalize_step(value)
    if step is None or step > len(case["steps"]):
        raise ApiError(f"Passo inválido. Escolha um passo entre 1 e {len(case['steps'])}.")
    return step


def _load_evidences(ev_list, step_count):
    out = []
    for item in ev_list:
        fname = item["filename"] if isinstance(item, dict) else str(item)
        if EVIDENCE_NAME_RE.fullmatch(fname) and os.path.exists(os.path.join(OUT_DIR, fname)):
            step = _normalize_step(item.get("step")) if isinstance(item, dict) else None
            if step is not None and step > step_count:
                step = None
            caption = str(item.get("caption", "")) if isinstance(item, dict) else ""
            out.append({
                "filename": fname,
                "step": step,
                "caption": caption,
                "data_url": _data_url_from_file(fname),
            })
    return out


def parse_step(step):
    """Aceita dict estruturado ou string '1. Ação — Dado: X -> Esperado: Y'."""
    if isinstance(step, dict):
        return (
            step.get("action", ""),
            step.get("data", "—"),
            step.get("expected", "—"),
        )
    s = re.sub(r'^\d+\.\s*', '', str(step)).strip()
    m = re.match(r'^(.*?)\s*[—–-]\s*Dado:\s*(.*?)\s*(?:→|->)\s*Esperado:\s*(.*)$', s)
    if m:
        return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    return s, "—", "—"


def case_fingerprint(case):
    """Hash do conteúdo que define o teste (título, passos, resultado esperado).
    Se mudar entre duas gerações do plano, o resultado salvo pode não valer mais."""
    steps = [list(parse_step(s)) for s in case.get("steps", [])]
    raw = json.dumps([case.get("title", ""), steps, case.get("expected", "")], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def requirements_matrix():
    """Rastreabilidade: requisito -> casos que o cobrem -> resultado consolidado."""
    reqs = PLAN_DATA.get("requirements") or []
    if not reqs:
        return []
    out = []
    for r in reqs:
        rid = str(r.get("id", "")).strip()
        covering = [c["id"] for c in PLAN_DATA["cases"] if rid and rid in [str(x).strip() for x in c.get("covers", [])]]
        statuses = [STATE["cases"][cid]["status"] for cid in covering if cid in STATE["cases"]]
        if not covering:
            result = "NO_COVERAGE"
        elif "FAIL" in statuses:
            result = "FAIL"
        elif "BLOCKED" in statuses:
            result = "BLOCKED"
        elif all(x == "PASS" for x in statuses):
            result = "PASS"
        else:
            result = "NOT_RUN"
        out.append({
            "id": rid,
            "text": str(r.get("text", "")),
            "pr_status": str(r.get("pr_status", "")),
            "cases": covering,
            "result": result,
        })
    return out


def _natural_key(name):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def build_initial_state():
    state = {
        "connected": False,
        "target_url": PLAN_DATA.get("default_url", "https://"),
        "cases": {
            c["id"]: {"status": "NOT_RUN", "notes": "", "evidences": [], "fingerprint": case_fingerprint(c), "stale": False}
            for c in PLAN_DATA["cases"]
        },
    }
    plan_cases = {c["id"]: c for c in PLAN_DATA["cases"]}
    saved = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                saved = json.load(fh).get("state", {})
        except Exception as e:
            print(f"Aviso: não consegui ler {STATE_FILE} ({e}); começando sem estado salvo.")
            saved = {}
    if saved.get("target_url"):
        state["target_url"] = saved["target_url"]
    saved_cases = saved.get("cases", {})
    for cid, st in state["cases"].items():
        s = saved_cases.get(cid)
        if s:
            st["status"] = s.get("status", "NOT_RUN")
            if st["status"] not in VALID_STATUS:
                st["status"] = "NOT_RUN"
            st["notes"] = s.get("notes", "")
            st["evidences"] = _load_evidences(s.get("evidences", []), len(plan_cases[cid]["steps"]))
            # Plano regerado com o mesmo ID mas conteúdo diferente: sinaliza para o QA decidir.
            saved_fp = s.get("fingerprint")
            if saved_fp and saved_fp != st["fingerprint"] and (st["status"] != "NOT_RUN" or st["evidences"] or st["notes"]):
                st["fingerprint"] = saved_fp  # mantém o antigo até o QA resolver
                st["stale"] = True
    for cid, s in saved_cases.items():
        if cid not in state["cases"]:
            ORPHAN_CASES[cid] = s
    # Prints que existem em disco mas não estão no estado (ex.: estado perdido): reanexa ao caso pelo nome.
    known = {e["filename"] for st in state["cases"].values() for e in st["evidences"]}
    for fname in sorted(os.listdir(OUT_DIR), key=_natural_key):
        m = re.match(r"^(.+?)(?:_passo_(\d+))?_evidencia_\d+\.(png|jpe?g|gif|webp)$", fname, re.I)
        if m and fname not in known and m.group(1) in state["cases"]:
            step_num = _normalize_step(m.group(2))
            state["cases"][m.group(1)]["evidences"].append({
                "filename": fname,
                "step": step_num,
                "caption": "",
                "data_url": _data_url_from_file(fname),
            })
    return state


EDIT_FIELDS = ("title", "objective", "preconditions", "expected", "covers", "steps")
EDITS = {}            # id do caso -> {"base_fp", "base_case", "edited_at"}: edição manual ativa
EDIT_NOTICES = set()  # casos cuja edição foi substituída por um plano regerado (aviso na tela)


def _case_by_id(cid):
    return next((c for c in PLAN_DATA["cases"] if c["id"] == cid), None)


def _normalize_steps(steps):
    return [
        {"action": a, "data": d, "expected": e}
        for a, d, e in (parse_step(x) for x in steps)
    ]


def save_edits():
    tmp = EDITS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"ticket": PLAN_DATA["ticket"], "edits": EDITS}, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, EDITS_FILE)


def apply_saved_edits():
    """Reaplica edições manuais do QA ao abrir o Runner.
    - Plano gerado igual ao que foi editado (mesmo fingerprint de base): a edição do QA vale.
    - Plano regerado com conteúdo novo para o caso: o plano novo vale e a edição antiga fica
      arquivada em 'superseded' no arquivo de edições (nada se perde)."""
    if not os.path.exists(EDITS_FILE):
        return
    try:
        with open(EDITS_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh).get("edits", {})
    except Exception as e:
        print(f"Aviso: não consegui ler {EDITS_FILE} ({e}); edições manuais ignoradas.")
        return
    for cid, e in saved.items():
        case = _case_by_id(cid)
        if not case:
            continue
        if case_fingerprint(case) == e.get("base_fp"):
            for k in EDIT_FIELDS:
                if k in e.get("case", {}):
                    case[k] = e["case"][k]
            case["edited_at"] = e.get("edited_at")
            EDITS[cid] = e
        else:
            EDIT_NOTICES.add(cid)
            e["superseded_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            print(f"Aviso: o plano de {cid} foi regerado; a edição manual anterior foi substituída (guardada em {EDITS_FILE}).")
            EDITS.setdefault("_superseded", []).append({"id": cid, **e})
    if EDIT_NOTICES:
        save_edits()


apply_saved_edits()
STATE = build_initial_state()


def save_state():
    """Grava plano e estado de forma atômica (sem os base64 dos prints: eles ficam nos arquivos de imagem)."""
    with SAVE_LOCK:
        try:
            cases = {
                cid: {
                    "status": st["status"],
                    "notes": st["notes"],
                    "fingerprint": st.get("fingerprint"),
                    "evidences": [
                        {
                            "filename": e["filename"],
                            "step": e.get("step"),
                            "caption": e.get("caption", ""),
                        }
                        for e in st["evidences"]
                    ],
                }
                for cid, st in STATE["cases"].items()
            }
            cases.update({k: v for k, v in ORPHAN_CASES.items() if k not in cases})
            payload = {
                "ticket": PLAN_DATA["ticket"],
                "saved_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "state": {"connected": False, "target_url": STATE["target_url"], "cases": cases},
            }
            for path, data in ((STATE_FILE, payload), (PLAN_COPY, PLAN_DATA)):
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, path)
        except Exception as e:
            print(f"Aviso: falha ao salvar o estado: {e}")


save_state()
print(f"Dados em: {DATA_DIR}")

PW_LOCK = threading.Lock()
PW_CMD = None
PW_REQ_EVENT = threading.Event()
PW_DONE_EVENT = threading.Event()
PW_RESULT = None


def _next_evidence_filename(tc_id, ext, step=None):
    idx = len(STATE["cases"][tc_id]["evidences"]) + 1
    prefix = f"{tc_id}_passo_{step}_evidencia_" if step else f"{tc_id}_evidencia_"
    while True:  # nunca sobrescreve um print existente
        fname = f"{prefix}{idx}.{ext}"
        fpath = os.path.join(OUT_DIR, fname)
        if not os.path.exists(fpath):
            return fname, fpath
        idx += 1


def playwright_worker():
    global PW_RESULT
    with sync_playwright() as p:
        browser = None
        context = None
        page = None
        while True:
            PW_REQ_EVENT.wait()
            PW_REQ_EVENT.clear()
            action, payload = PW_CMD
            try:
                if action == "open":
                    # O usuário pode ter fechado a janela do Chrome: recria o que faltar.
                    if browser is None or not browser.is_connected():
                        browser, context, page = None, None, None
                        try:
                            browser = p.chromium.launch(headless=False, channel="chrome")
                        except Exception:
                            browser = p.chromium.launch(headless=False)
                    if context is None:
                        context = browser.new_context(viewport={"width": 1366, "height": 768})
                    if page is None or page.is_closed():
                        page = context.new_page()
                    url = payload["url"]
                    if not url.startswith("http"):
                        url = "https://" + url
                    page.goto(url, wait_until="domcontentloaded")
                    with SAVE_LOCK:
                        STATE["connected"] = True
                        STATE["target_url"] = url
                        save_state()
                    PW_RESULT = {"ok": True}

                elif action == "screenshot":
                    if browser is None or not browser.is_connected() or page is None or page.is_closed():
                        with SAVE_LOCK:
                            STATE["connected"] = False
                        PW_RESULT = {"ok": False, "error": "Chrome não está aberto. Clique em 'Abrir sistema no Chrome' primeiro."}
                    else:
                        tc_id = payload["tc_id"]
                        step = _normalize_step(payload.get("step"))
                        caption = str(payload.get("caption", "")).strip()
                        with SAVE_LOCK:
                            fname, fpath = _next_evidence_filename(tc_id, "png", step=step)
                        raw_bytes = page.screenshot(path=fpath, full_page=False)
                        b64 = base64.b64encode(raw_bytes).decode("ascii")
                        ev = {
                            "filename": fname,
                            "step": step,
                            "caption": caption,
                            "data_url": f"data:image/png;base64,{b64}",
                        }
                        with SAVE_LOCK:
                            STATE["cases"][tc_id]["evidences"].append(ev)
                            save_state()
                        PW_RESULT = {"ok": True, "evidence": ev}

                elif action == "pdf":
                    # page.pdf() só funciona em Chromium headless: usa um navegador próprio, separado do de execução.
                    pdf_browser = None
                    for launch_kwargs in ({}, {"channel": "chrome"}):  # 1º Chromium do Playwright; 2º Chrome do sistema
                        try:
                            pdf_browser = p.chromium.launch(headless=True, **launch_kwargs)
                            break
                        except Exception:
                            continue
                    if pdf_browser is None:
                        raise RuntimeError(
                            "Nenhum navegador headless disponível para gerar o PDF. "
                            "Rode 'python3 -m playwright install chromium' no ambiente do Runner ou instale o Google Chrome."
                        )
                    try:
                        pdf_page = pdf_browser.new_page()
                        pdf_page.set_content(payload["html"], wait_until="load")
                        pdf_page.emulate_media(media="print")
                        pdf_page.pdf(
                            path=payload["path"],
                            format="A4",
                            print_background=True,
                            margin={"top": "0", "right": "0", "bottom": "0", "left": "0"},
                        )
                    finally:
                        pdf_browser.close()
                    PW_RESULT = {"ok": True}
            except Exception as e:
                PW_RESULT = {"ok": False, "error": str(e)}
            finally:
                PW_DONE_EVENT.set()


def run_pw(action, payload=None, timeout=60):
    global PW_CMD
    with PW_LOCK:
        PW_CMD = (action, payload or {})
        PW_DONE_EVENT.clear()
        PW_REQ_EVENT.set()
        if not PW_DONE_EVENT.wait(timeout=timeout):
            return {"ok": False, "error": f"Timeout ao aguardar resposta do navegador ({timeout}s)."}
        return PW_RESULT


def _render_evidence_card_html(ev):
    step_badge = (
        f'<span style="background:#1d4ed8;color:#fff;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:700;margin-right:8px;">Passo {ev["step"]}</span>'
        if ev.get("step")
        else '<span style="background:#334155;color:#cbd5e1;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:600;margin-right:8px;">Geral</span>'
    )
    cap_html = (
        f'<span style="color:#f8fafc;font-weight:600;font-size:12.5px;">{html.escape(ev["caption"])}</span> '
        if ev.get("caption")
        else ""
    )
    return (
        '<div style="margin-top:12px;background:#0f172a;padding:10px;border-radius:8px;border:1px solid #334155;">'
        f'<div style="margin-bottom:6px;display:flex;align-items:center;flex-wrap:wrap;gap:6px;">'
        f'{step_badge}{cap_html}'
        f'<span style="font-size:11.5px;color:#64748b;">({html.escape(ev["filename"])})</span>'
        '</div>'
        f'<img src="{ev["data_url"]}" style="max-width:100%;border-radius:6px;border:1px solid #334155;display:block;"/>'
        '</div>'
    )


_RESULT_LABEL = {"PASS": "Aprovado", "FAIL": "Reprovado", "BLOCKED": "Bloqueado", "NOT_RUN": "Pendente", "NO_COVERAGE": "Sem cobertura"}
_RESULT_COLOR = {"PASS": "#16a34a", "FAIL": "#dc2626", "BLOCKED": "#d97706", "NOT_RUN": "#64748b", "NO_COVERAGE": "#dc2626"}
_PR_LABEL = {"implementado": "✅ Implementado", "parcial": "⚠️ Parcial / diferente", "nao_encontrado": "❌ Não encontrado no PR"}


def _render_matrix_html():
    matrix = requirements_matrix()
    if not matrix:
        return ""
    rows = ""
    for r in matrix:
        pr = _PR_LABEL.get(r["pr_status"], html.escape(r["pr_status"]) or "—")
        rows += (
            '<tr>'
            f'<td style="padding:8px 10px;border:1px solid #334155;color:#93c5fd;font-weight:700;white-space:nowrap;">{html.escape(r["id"])}</td>'
            f'<td style="padding:8px 10px;border:1px solid #334155;color:#f1f5f9;">{html.escape(r["text"])}</td>'
            f'<td style="padding:8px 10px;border:1px solid #334155;color:#cbd5e1;">{pr}</td>'
            f'<td style="padding:8px 10px;border:1px solid #334155;color:#cbd5e1;">{html.escape(", ".join(r["cases"])) or "—"}</td>'
            f'<td style="padding:8px 10px;border:1px solid #334155;text-align:center;"><span style="background:{_RESULT_COLOR[r["result"]]};color:#fff;padding:2px 10px;border-radius:999px;font-size:11.5px;font-weight:700;">{_RESULT_LABEL[r["result"]]}</span></td>'
            '</tr>'
        )
    return (
        '<div class="card-block" style="margin-bottom:24px;">'
        '<h2 style="margin:0 0 10px;font-size:16px;color:#f8fafc;">Rastreabilidade: requisitos × casos de teste</h2>'
        '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">'
        '<thead><tr style="background:#0f172a;color:#93c5fd;">'
        '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;">Req.</th>'
        '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;">Requisito</th>'
        '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;">PR × Card</th>'
        '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;">Casos</th>'
        '<th style="padding:8px 10px;border:1px solid #334155;">Resultado</th>'
        '</tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
    )


def build_report_html():
    total = len(PLAN_DATA["cases"])
    passed = sum(1 for v in STATE["cases"].values() if v["status"] == "PASS")
    failed = sum(1 for v in STATE["cases"].values() if v["status"] == "FAIL")
    blocked = sum(1 for v in STATE["cases"].values() if v["status"] == "BLOCKED")
    now = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
    desc = html.escape(PLAN_DATA.get("description") or PLAN_DATA.get("context") or "")

    desc_row = ""
    if desc:
        desc_row = (
            '<tr>'
            '<th style="width:130px;text-align:left;background:#162032;padding:10px 14px;border:1px solid #334155;color:#93c5fd;">Descrição</th>'
            f'<td colspan="3" style="padding:10px 14px;border:1px solid #334155;color:#cbd5e1;line-height:1.5;">{desc}</td>'
            '</tr>'
        )

    cards_html = ""
    for c in PLAN_DATA["cases"]:
        st = STATE["cases"][c["id"]]
        badge_color = {"PASS": "#16a34a", "FAIL": "#dc2626", "BLOCKED": "#d97706", "NOT_RUN": "#64748b"}[st["status"]]
        total_steps = len(c["steps"])

        # Agrupa evidências por passo e separa as gerais (ou vinculadas a passo inexistente)
        evs_by_step = {i: [] for i in range(1, total_steps + 1)}
        general_evs = []
        for ev in st["evidences"]:
            s_num = ev.get("step")
            if s_num in evs_by_step:
                evs_by_step[s_num].append(ev)
            else:
                general_evs.append(ev)

        rows_html = ""
        for idx, raw_step in enumerate(c["steps"], 1):
            act, dat, exp = parse_step(raw_step)
            step_evs = evs_by_step[idx]
            ev_indicator = (
                f'<div style="margin-top:4px;"><span style="background:#1e3a8a;color:#93c5fd;padding:1px 6px;border-radius:4px;font-size:10.5px;">📷 {len(step_evs)} print(s)</span></div>'
                if step_evs else ""
            )
            rows_html += (
                '<tr>'
                f'<td style="padding:8px 10px;border:1px solid #334155;text-align:center;color:#94a3b8;width:40px;">{idx}</td>'
                f'<td style="padding:8px 10px;border:1px solid #334155;color:#f1f5f9;">{html.escape(act)}{ev_indicator}</td>'
                f'<td style="padding:8px 10px;border:1px solid #334155;color:#94a3b8;">{html.escape(dat)}</td>'
                f'<td style="padding:8px 10px;border:1px solid #334155;color:#cbd5e1;">{html.escape(exp)}</td>'
                '</tr>'
            )

        # Renderiza evidências ordenadas cronologicamente por Passo (1..N) e depois as Gerais
        ordered_evs = []
        for idx in range(1, total_steps + 1):
            ordered_evs.extend(evs_by_step[idx])
        ordered_evs.extend(general_evs)

        imgs_html = (
            "".join(_render_evidence_card_html(ev) for ev in ordered_evs)
            or '<p style="color:#64748b;font-size:13px;margin:6px 0 0;">Nenhuma evidência anexada.</p>'
        )

        notes_safe = html.escape(st["notes"]) if st["notes"] else "—"
        stale_html = (
            '<p style="background:#451a03;color:#fbbf24;border:1px solid #d97706;border-radius:6px;padding:6px 10px;font-size:12px;margin:0 0 10px;">'
            '⚠ O conteúdo deste caso mudou desde a última execução registrada. Revalide o resultado.</p>'
            if st.get("stale") else ""
        )
        edited_html = (
            '<p style="color:#fbbf24;font-size:12px;margin:0 0 6px 0;">✎ Caso ajustado manualmente pelo QA em '
            + html.escape(str(c["edited_at"]).replace("T", " ")[:16]) + ' (difere do plano gerado a partir do card).</p>'
            if c.get("edited_at") else ""
        )
        covers = ", ".join(str(x) for x in c.get("covers", []))
        covers_html = (
            f'<p style="color:#94a3b8;font-size:12px;margin:0 0 6px 0;"><strong>Cobre:</strong> {html.escape(covers)}</p>' if covers else ""
        )

        cards_html += (
            '<div class="card-block">'
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">'
            f'<span style="font-weight:700;color:#93c5fd;font-size:14px;">{html.escape(c["id"])}</span>'
            f'<span style="background:{badge_color};color:#fff;padding:3px 12px;border-radius:999px;font-size:12px;font-weight:700;">{st["status"]}</span>'
            '</div>'
            f'<h3 style="margin:0 0 6px 0;font-size:17px;color:#f8fafc;">{html.escape(c["title"])}</h3>'
            f'{stale_html}{edited_html}{covers_html}'
            f'<p style="color:#cbd5e1;font-size:13px;margin:0 0 8px 0;">{html.escape(c["objective"])}</p>'
            f'<p style="color:#94a3b8;font-size:12px;margin:0 0 12px 0;"><strong>Pré-condições:</strong> {html.escape(c["preconditions"])}</p>'
            '<table style="width:100%;border-collapse:collapse;font-size:12.5px;margin-bottom:12px;">'
            '<thead>'
            '<tr style="background:#0f172a;color:#93c5fd;">'
            '<th style="padding:8px 10px;border:1px solid #334155;width:40px;">#</th>'
            '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;width:36%;">Passo / Ação</th>'
            '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;width:24%;">Dado de Entrada</th>'
            '<th style="padding:8px 10px;border:1px solid #334155;text-align:left;width:40%;">Resultado Esperado</th>'
            '</tr>'
            '</thead>'
            f'<tbody>{rows_html}</tbody>'
            '</table>'
            f'<p style="font-size:13px;margin:8px 0;color:#f8fafc;"><strong>Resultado Final Esperado:</strong> <span style="color:#cbd5e1;">{html.escape(c["expected"])}</span></p>'
            '<div style="background:#0f172a;padding:10px 12px;border-radius:8px;margin-top:8px;font-size:13px;color:#e2e8f0;border:1px solid #334155;">'
            f'<strong>Resultado obtido / observações:</strong> {notes_safe}'
            '</div>'
            f'<div style="margin-top:12px;color:#f8fafc;font-size:13px;"><strong>Evidências ({len(ordered_evs)}):</strong>{imgs_html}</div>'
            '</div>'
        )

    template = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8"><title>Relatório de Testes - __TICKET__</title>
<style>
  * {
    box-sizing: border-box;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
  }
  html, body {
    background-color: #0f172a !important;
    color: #f8fafc !important;
    font-family: Inter, system-ui, sans-serif;
    margin: 0;
    padding: 0;
  }
  .wrapper { max-width: 1020px; margin: 0 auto; padding: 32px; }
  .card-block {
    background-color: #1e293b !important;
    border: 1px solid #334155 !important;
    border-radius: 12px;
    padding: 20px;
    margin-bottom: 20px;
    page-break-inside: avoid;
  }
  .stat-box { background-color: #1e293b !important; padding: 12px 16px; border-radius: 10px; font-size: 14px; }
  @page { margin: 0; size: auto; }
  @media print {
    .no-print { display: none !important; }
    html, body { background-color: #0f172a !important; min-height: 100vh; }
    .wrapper { padding: 24px 32px; }
  }
</style>
</head>
<body>
<div class="wrapper">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:18px;">
        <div>
            <h1 style="margin:0;font-size:22px;color:#f8fafc;">Relatório de Execução de Testes</h1>
            <p style="color:#94a3b8;margin:4px 0 0 0;font-size:13px;">Gerado em __NOW__</p>
        </div>
        <div class="no-print" style="display:flex;gap:8px;">
            <a href="/report.pdf" download style="background:#334155;color:#fff;text-decoration:none;padding:10px 16px;border-radius:8px;font-weight:600;font-size:13.33px;">Baixar PDF</a>
            <button onclick="uploadJira()" id="jiraBtn" style="background:#2563eb;color:#fff;border:none;padding:10px 16px;border-radius:8px;cursor:pointer;font-weight:600;">Anexar PDF no Jira</button>
        </div>
    </div>

    <table style="width:100%;border-collapse:collapse;margin-bottom:20px;background:#1e293b;font-size:13.5px;">
        <tr>
            <th style="width:130px;text-align:left;background:#162032;padding:10px 14px;border:1px solid #334155;color:#93c5fd;">Chave</th>
            <td style="width:160px;padding:10px 14px;border:1px solid #334155;font-weight:700;color:#60a5fa;">__TICKET__</td>
            <th style="width:110px;text-align:left;background:#162032;padding:10px 14px;border:1px solid #334155;color:#93c5fd;">Card / Nome</th>
            <td style="padding:10px 14px;border:1px solid #334155;font-weight:600;color:#f8fafc;">__FEATURE__</td>
        </tr>
        __DESC_ROW__
    </table>

    <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:24px;">
        <div class="stat-box" style="border:1px solid #334155;">Total: <strong>__TOTAL__</strong></div>
        <div class="stat-box" style="border:1px solid #16a34a;color:#4ade80;">Aprovados: <strong>__PASSED__</strong></div>
        <div class="stat-box" style="border:1px solid #dc2626;color:#f87171;">Reprovados: <strong>__FAILED__</strong></div>
        <div class="stat-box" style="border:1px solid #d97706;color:#fbbf24;">Bloqueados: <strong>__BLOCKED__</strong></div>
    </div>
    __MATRIX__
    __CARDS__
</div>
<script>
async function uploadJira() {
    const btn = document.getElementById('jiraBtn');
    btn.innerText = 'Enviando...'; btn.disabled = true;
    try {
        const r = await fetch('/api/upload-jira', {method:'POST'});
        const d = await r.json();
        alert(d.ok
            ? 'PDF anexado com sucesso em: ' + d.tickets.join(', ') + ' (' + d.size_kb + ' KB)'
            : 'Erro: ' + d.error);
        btn.innerText = d.ok ? 'Anexado!' : 'Anexar PDF no Jira';
    } catch (e) {
        alert('Erro: ' + e);
        btn.innerText = 'Anexar PDF no Jira';
    }
    btn.disabled = false;
}
</script>
</body></html>"""

    return (
        template
        .replace("__TICKET__", html.escape(PLAN_DATA["ticket"]))
        .replace("__FEATURE__", html.escape(PLAN_DATA["feature_name"]))
        .replace("__NOW__", now)
        .replace("__DESC_ROW__", desc_row)
        .replace("__TOTAL__", str(total))
        .replace("__PASSED__", str(passed))
        .replace("__FAILED__", str(failed))
        .replace("__BLOCKED__", str(blocked))
        .replace("__MATRIX__", _render_matrix_html())
        .replace("__CARDS__", cards_html)
    )


UI_HTML = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<title>QA Evidence Runner</title>
<style>
  * { box-sizing: border-box; font-family: Inter, -apple-system, BlinkMacSystemFont, sans-serif; }
  body { background: #0d1117; color: #e6edf3; margin: 0; padding: 24px 32px; }
  .container { max-width: 1180px; margin: 0 auto; }
  .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; }
  .header h1 { margin: 0; font-size: 20px; color: #f0f6fc; }
  .btn-report { background: #238636; color: #fff; border: none; padding: 10px 18px; border-radius: 8px; cursor: pointer; font-weight: 600; text-decoration: none; font-size: 13px; }
  .btn-report:hover { background: #2ea043; }

  .zephyr-header { width: 100%; border-collapse: collapse; background: #161b22; margin-bottom: 16px; border-radius: 8px; overflow: hidden; }
  .zephyr-header th { background: #1c2128; color: #79c0ff; text-align: left; padding: 11px 14px; border: 1px solid #30363d; font-size: 13px; width: 120px; }
  .zephyr-header td { padding: 11px 14px; border: 1px solid #30363d; font-size: 14px; color: #e6edf3; line-height: 1.5; }
  .ticket-key { font-weight: 700; color: #58a6ff; font-size: 15px; white-space: nowrap; }
  .card-title-main { font-weight: 700; font-size: 16px; color: #f0f6fc; }

  .panel { background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; }
  .panel h2 { margin: 0 0 4px; font-size: 14px; color: #f0f6fc; }
  .panel .sub { color: #8b949e; font-size: 12.5px; margin: 0 0 10px; }
  .url-row { display: flex; gap: 10px; }
  .url-row input { flex: 1; background: #0d1117; border: 1px solid #30363d; color: #e6edf3; padding: 9px 14px; border-radius: 8px; font-size: 13.5px; }
  .btn-chrome { background: #6366f1; color: #fff; border: none; padding: 9px 18px; border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 13px; }
  .btn-chrome:hover { background: #4f46e5; }
  .status-line { margin-top: 8px; font-size: 12px; color: #8b949e; }

  .progress-bar { display: flex; justify-content: space-between; align-items: center; }
  .filter-pills { display: flex; gap: 6px; }
  .pill { background: #21262d; border: 1px solid #30363d; color: #c9d1d9; padding: 5px 10px; border-radius: 6px; font-size: 12px; cursor: pointer; }
  .pill.active { background: #388bfd26; border-color: #58a6ff; color: #79c0ff; font-weight: 600; }

  .cases-list { display: flex; flex-direction: column; gap: 18px; margin-top: 18px; }
  .card { background: #161b22; border: 1px solid #30363d; border-radius: 12px; padding: 20px 22px; }
  .card-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
  .tc-tag { background: #1f2937; color: #79c0ff; padding: 4px 10px; border-radius: 6px; font-size: 12px; font-weight: 700; }
  .st-tag { padding: 4px 12px; border-radius: 999px; font-size: 11px; font-weight: 700; background: #21262d; color: #8b949e; }
  .st-PASS { background: rgba(34,197,94,0.15); color: #4ade80; }
  .st-FAIL { background: rgba(239,68,68,0.15); color: #f87171; }
  .st-BLOCKED { background: rgba(245,158,11,0.15); color: #fbbf24; }
  .card h3 { margin: 0 0 6px; font-size: 17px; color: #f0f6fc; }
  .meta-row { display: flex; flex-wrap: wrap; gap: 16px; font-size: 12.5px; color: #8b949e; margin-bottom: 14px; }
  .meta-row strong { color: #c9d1d9; }

  .steps-table { width: 100%; border-collapse: collapse; margin-bottom: 14px; font-size: 13px; background: #0d1117; }
  .steps-table th { background: #1c2128; color: #79c0ff; text-align: left; padding: 9px 12px; border: 1px solid #30363d; font-size: 12px; font-weight: 600; }
  .steps-table td { padding: 9px 12px; border: 1px solid #30363d; color: #c9d1d9; vertical-align: top; line-height: 1.45; }
  .steps-table td.col-num { width: 42px; text-align: center; color: #8b949e; font-weight: 600; }
  .steps-table td.col-act { width: 33%; color: #f0f6fc; }
  .steps-table td.col-dat { width: 22%; color: #a5d6ff; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .steps-table td.col-exp { width: 35%; color: #c9d1d9; }
  .steps-table td.col-ev { width: 10%; text-align: center; white-space: nowrap; }
  .steps-table tr.step-drop-over td { background: rgba(37, 99, 235, 0.16); border-color: #2563eb; }
  .steps-table tr.active-step td { background: rgba(59, 130, 246, 0.08); }

  .step-ev-actions { display: flex; gap: 4px; justify-content: center; align-items: center; }
  .btn-step-mini { background: #21262d; border: 1px solid #30363d; color: #c9d1d9; border-radius: 5px; padding: 4px 7px; font-size: 11.5px; cursor: pointer; }
  .btn-step-mini:hover { background: #2563eb; border-color: #2563eb; color: #fff; }
  .step-ev-badge { display: inline-block; margin-top: 4px; background: #1f2937; color: #79c0ff; border-radius: 999px; padding: 1px 7px; font-size: 10.5px; font-weight: 700; }

  .expected-box { background: #0d1117; border-left: 3px solid #388bfd; padding: 9px 12px; border-radius: 4px; font-size: 13px; margin-bottom: 14px; color: #c9d1d9; }
  .expected-box strong { color: #f0f6fc; }

  .bottom-controls { display: grid; grid-template-columns: 1fr auto; gap: 16px; align-items: start; }
  textarea { width: 100%; background: #0d1117; border: 1px solid #30363d; color: #e6edf3; border-radius: 8px; padding: 10px 12px; font-size: 13px; resize: vertical; min-height: 58px; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .btn { border: none; padding: 9px 14px; border-radius: 8px; font-size: 12px; font-weight: 700; cursor: pointer; }
  .btn-cap { background: #2563eb; color: #fff; }
  .btn-cap:hover { background: #1d4ed8; }
  .btn-att { background: #374151; color: #fff; }
  .btn-att:hover { background: #4b5563; }
  .card.drop-over { border-color: #2563eb; box-shadow: 0 0 0 2px #2563eb55; }
  .card.active-case { border-color: #3b82f6; }
  .btn-pass { background: #22c55e; color: #052e16; }
  .btn-fail { background: #ef4444; color: #fff; }
  .btn-blk { background: #f59e0b; color: #451a03; }
  .btn-clr { background: #21262d; color: #c9d1d9; border: 1px solid #30363d; }

  .edited-tag { background: rgba(245,158,11,0.15); color: #fbbf24; border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 700; margin-left: 8px; }
  .btn-edit { background: transparent; border: 1px solid #30363d; color: #c9d1d9; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 600; cursor: pointer; margin-right: 8px; }
  .btn-edit:hover { border-color: #58a6ff; color: #79c0ff; }
  .card.editing { border-color: #d29922; box-shadow: 0 0 0 2px rgba(210,153,34,0.25); }
  .edit-form label { display: block; font-size: 12px; font-weight: 600; color: #8b949e; margin: 10px 0 4px; }
  .edit-form input[type=text], .edit-form textarea { width: 100%; background: #0d1117; border: 1px solid #30363d; color: #e6edf3; border-radius: 6px; padding: 7px 10px; font-size: 13px; font-family: inherit; }
  .edit-form textarea { min-height: 54px; resize: vertical; }
  .edit-form input:focus, .edit-form textarea:focus { outline: none; border-color: #58a6ff; }
  .edit-steps td { vertical-align: top; }
  .edit-steps td.col-ctl { width: 92px; white-space: nowrap; text-align: center; }
  .edit-hint { background: rgba(56,139,253,0.1); border: 1px solid #1f6feb; color: #79c0ff; border-radius: 8px; padding: 8px 12px; font-size: 12px; margin-bottom: 8px; }
  .edit-actions { display: flex; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
  .stale-box { background: rgba(245,158,11,0.12); border: 1px solid #d97706; color: #fbbf24; border-radius: 8px; padding: 9px 12px; font-size: 12.5px; margin-bottom: 12px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .stale-box button { border: 1px solid #d97706; background: transparent; color: #fbbf24; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 600; cursor: pointer; }
  .stale-box button:hover { background: #d97706; color: #451a03; }
  .matrix { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 8px; }
  .matrix th { background: #1c2128; color: #79c0ff; text-align: left; padding: 7px 10px; border: 1px solid #30363d; font-size: 12px; }
  .matrix td { padding: 7px 10px; border: 1px solid #30363d; color: #c9d1d9; vertical-align: top; }
  .res-tag { padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 700; background: #21262d; color: #8b949e; white-space: nowrap; }
  .res-PASS { background: rgba(34,197,94,0.15); color: #4ade80; }
  .res-FAIL, .res-NO_COVERAGE { background: rgba(239,68,68,0.15); color: #f87171; }
  .res-BLOCKED { background: rgba(245,158,11,0.15); color: #fbbf24; }
  .ev-list { margin-top: 14px; font-size: 12px; color: #8b949e; }
  .ev-thumbs { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; margin-top: 10px; }
  .ev-item { position: relative; background: #0d1117; border: 1px solid #30363d; border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; }
  .ev-item img { width: 100%; height: 115px; object-fit: cover; display: block; cursor: pointer; border-bottom: 1px solid #30363d; }
  .ev-del { position: absolute; top: 5px; right: 5px; background: rgba(0,0,0,0.82); color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 11px; padding: 3px 7px; }
  .ev-del:hover { background: #dc2626; }
  .ev-meta { padding: 8px; display: flex; flex-direction: column; gap: 6px; }
  .ev-meta select, .ev-meta input {
    width: 100%;
    background: #161b22;
    border: 1px solid #30363d;
    color: #e6edf3;
    border-radius: 5px;
    padding: 5px 7px;
    font-size: 11.5px;
  }
  .ev-meta select:focus, .ev-meta input:focus { outline: none; border-color: #58a6ff; }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>QA Evidence Runner</h1>
    <a href="/report" target="_blank" class="btn-report">Abrir relatório</a>
  </div>

  <table class="zephyr-header">
    <tr>
      <th>Chave</th>
      <td class="ticket-key" id="ticketKey" style="width:150px;">—</td>
      <th>Nome do Card</th>
      <td class="card-title-main" id="featureTitle">Carregando...</td>
    </tr>
    <tr id="descRow" style="display:none;">
      <th>Contexto</th>
      <td colspan="3" id="featureDesc"></td>
    </tr>
  </table>

  <div class="panel">
    <h2>Navegador de execução</h2>
    <p class="sub">Abre uma janela dedicada do Chrome controlada pelo Playwright. Faça seu login manualmente nela.</p>
    <div class="url-row">
      <input type="text" id="urlInput" placeholder="https://seu-sistema.exemplo.com" />
      <button class="btn-chrome" onclick="openChrome()">Abrir sistema no Chrome</button>
    </div>
    <div class="status-line" id="connStatus">Chrome ainda não conectado.</div>
  </div>

  <div class="panel progress-bar">
    <div>
      <h2 style="margin:0 0 3px;">Progresso da execução</h2>
      <span class="sub" id="progressText" style="margin:0;">0 de 0 concluídos</span>
    </div>
    <div class="filter-pills">
      <button class="pill active" onclick="setFilter('ALL', this)">Todos</button>
      <button class="pill" onclick="setFilter('NOT_RUN', this)">Pendentes</button>
      <button class="pill" onclick="setFilter('PASS', this)">Aprovados</button>
      <button class="pill" onclick="setFilter('FAIL', this)">Reprovados</button>
    </div>
  </div>

  <div class="panel" id="matrixPanel" style="display:none;">
    <h2>Rastreabilidade: requisitos × casos</h2>
    <p class="sub">Cada requisito do card e o resultado consolidado dos casos que o cobrem.</p>
    <table class="matrix"><thead><tr><th>Req.</th><th>Requisito</th><th>PR × Card</th><th>Casos</th><th>Resultado</th></tr></thead><tbody id="matrixBody"></tbody></table>
  </div>

  <div class="cases-list" id="cardsGrid"></div>
</div>

<script>
let DATA = null;
let CURRENT_FILTER = 'ALL';

function esc(str) {
  return String(str || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

const RES_LABEL = { PASS: 'Aprovado', FAIL: 'Reprovado', BLOCKED: 'Bloqueado', NOT_RUN: 'Pendente', NO_COVERAGE: 'Sem cobertura' };
const PR_LABEL = { implementado: '✅ Implementado', parcial: '⚠️ Parcial / diferente', nao_encontrado: '❌ Não encontrado no PR' };

// Todas as chamadas passam por aqui: erros do servidor aparecem para o usuário em vez de falhar em silêncio.
async function api(path, payload) {
  try {
    const r = await fetch(path, { method: 'POST', body: JSON.stringify(payload || {}) });
    const d = await r.json();
    if (!d.ok) alert('Erro: ' + (d.error || 'falha desconhecida'));
    return d;
  } catch (e) {
    alert('Erro de comunicação com o Runner: ' + e);
    return { ok: false, error: String(e) };
  }
}

// ---- Edição de casos/passos (rascunhos ficam em memória até Salvar; render() não os perde) ----
const EDITING = {};

function findCase(id) { return DATA.plan.cases.find(c => c.id === id); }

function startEdit(id) {
  const c = findCase(id);
  EDITING[id] = {
    title: c.title || '', objective: c.objective || '', preconditions: c.preconditions || '',
    expected: c.expected || '', covers: (c.covers || []).join(', '),
    steps: c.steps.map((raw, i) => ({ ...parseStep(raw), orig: i + 1 })),
  };
  render();
}
function cancelEdit(id) { delete EDITING[id]; render(); }
function draftSet(id, field, value) { EDITING[id][field] = value; }
function draftStep(id, i, field, value) { EDITING[id].steps[i][field] = value; }
function addStep(id) { EDITING[id].steps.push({ action: '', data: '', expected: '', orig: null }); render(); }
function delStep(id, i) {
  const d = EDITING[id];
  if (d.steps.length === 1) { alert('O caso precisa ter pelo menos um passo.'); return; }
  d.steps.splice(i, 1); render();
}
function moveStep(id, i, dir) {
  const a = EDITING[id].steps, j = i + dir;
  if (j < 0 || j >= a.length) return;
  [a[i], a[j]] = [a[j], a[i]]; render();
}
async function saveEdit(id) {
  const d = EDITING[id];
  const d2 = await api('/api/edit-case', {
    tc_id: id, title: d.title, objective: d.objective, preconditions: d.preconditions,
    expected: d.expected, covers: d.covers,
    steps: d.steps.map(s => ({ action: s.action, data: s.data, expected: s.expected, orig: s.orig })),
  });
  if (!d2.ok) return;            // o servidor já explicou o erro; o rascunho continua aberto
  delete EDITING[id];
  await loadState();
}
async function restoreCase(id) {
  if (!confirm('Restaurar o conteúdo original gerado pela skill? Suas alterações neste caso serão descartadas e os prints vinculados a passos voltarão para "Geral".')) return;
  const d = await api('/api/restore-case', { tc_id: id });
  if (d.ok) { delete EDITING[id]; await loadState(); }
}

function renderEditCard(c, st) {
  const d = EDITING[c.id];
  const hasResult = st.status !== 'NOT_RUN' || st.evidences.length || st.notes;
  const rows = d.steps.map((s, i) => `
    <tr>
      <td class="col-num">${i + 1}</td>
      <td><textarea oninput="draftStep('${esc(c.id)}', ${i}, 'action', this.value)" placeholder="Ação">${esc(s.action)}</textarea></td>
      <td><textarea oninput="draftStep('${esc(c.id)}', ${i}, 'data', this.value)" placeholder="Dado de entrada (ou —)">${esc(s.data === '—' ? '' : s.data)}</textarea></td>
      <td><textarea oninput="draftStep('${esc(c.id)}', ${i}, 'expected', this.value)" placeholder="Resultado esperado">${esc(s.expected)}</textarea></td>
      <td class="col-ctl">
        <button class="btn-step-mini" onclick="moveStep('${esc(c.id)}', ${i}, -1)" title="Subir passo">↑</button>
        <button class="btn-step-mini" onclick="moveStep('${esc(c.id)}', ${i}, 1)" title="Descer passo">↓</button>
        <button class="btn-step-mini" onclick="delStep('${esc(c.id)}', ${i})" title="Remover passo">✕</button>
      </td>
    </tr>`).join('');
  return `
    <div class="card editing edit-form" data-edit="${esc(c.id)}">
      <div class="card-top">
        <span class="tc-tag">${esc(c.id)}</span>
        <span class="st-tag">✎ EDITANDO</span>
      </div>
      <div class="edit-hint">
        Alterações valem só para este plano (não mudam o Jira). Prints ligados a um passo acompanham o passo se você reordená-lo; se remover o passo, o print vira "Geral".
        ${hasResult ? '<br><strong>Este caso já tem resultado/prints:</strong> se o conteúdo mudar, ele será marcado para revalidação.' : ''}
      </div>
      <label>Título</label>
      <input type="text" value="${esc(d.title)}" oninput="draftSet('${esc(c.id)}', 'title', this.value)" />
      <label>Objetivo</label>
      <textarea oninput="draftSet('${esc(c.id)}', 'objective', this.value)">${esc(d.objective)}</textarea>
      <label>Pré-condições</label>
      <textarea oninput="draftSet('${esc(c.id)}', 'preconditions', this.value)">${esc(d.preconditions)}</textarea>
      <label>Requisitos cobertos (ex: R1, R3)</label>
      <input type="text" value="${esc(d.covers)}" oninput="draftSet('${esc(c.id)}', 'covers', this.value)" />
      <label>Passos</label>
      <table class="steps-table edit-steps">
        <thead><tr><th style="width:42px;text-align:center;">#</th><th>Passo / Ação</th><th>Dado de Entrada</th><th>Resultado Esperado</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <button class="btn btn-att" onclick="addStep('${esc(c.id)}')">+ Adicionar passo</button>
      <label>Resultado final esperado</label>
      <textarea oninput="draftSet('${esc(c.id)}', 'expected', this.value)">${esc(d.expected)}</textarea>
      <div class="edit-actions">
        <button class="btn btn-pass" onclick="saveEdit('${esc(c.id)}')">Salvar alterações</button>
        <button class="btn btn-clr" onclick="cancelEdit('${esc(c.id)}')">Cancelar</button>
        ${c.edited_at ? `<button class="btn btn-blk" onclick="restoreCase('${esc(c.id)}')">Restaurar original</button>` : ''}
      </div>
    </div>`;
}

function renderMatrix() {
  const m = DATA.matrix || [];
  const panel = document.getElementById('matrixPanel');
  panel.style.display = m.length ? 'block' : 'none';
  document.getElementById('matrixBody').innerHTML = m.map(r => `
    <tr>
      <td><strong>${esc(r.id)}</strong></td>
      <td>${esc(r.text)}</td>
      <td>${esc(PR_LABEL[r.pr_status] || r.pr_status || '—')}</td>
      <td>${esc(r.cases.join(', ') || '—')}</td>
      <td><span class="res-tag res-${r.result}">${RES_LABEL[r.result]}</span></td>
    </tr>`).join('');
}

function parseStep(step) {
  if (typeof step === 'object' && step !== null) {
    return { action: step.action || '', data: step.data || '—', expected: step.expected || '—' };
  }
  const clean = String(step).replace(/^\d+\.\s*/, '').trim();
  const m = clean.match(/^(.*?)\s*[—–-]\s*Dado:\s*(.*?)\s*(?:→|->)\s*Esperado:\s*(.*)$/);
  if (m) return { action: m[1].trim(), data: m[2].trim(), expected: m[3].trim() };
  return { action: clean, data: '—', expected: '—' };
}

function openImageInNewTab(dataUrl) {
  const arr = dataUrl.split(',');
  const mime = arr[0].match(/:(.*?);/)[1];
  const bstr = atob(arr[1]);
  let n = bstr.length;
  const u8arr = new Uint8Array(n);
  while (n--) u8arr[n] = bstr.charCodeAt(n);
  const blobUrl = URL.createObjectURL(new Blob([u8arr], { type: mime }));
  window.open(blobUrl, '_blank');
}

function setFilter(f, btn) {
  CURRENT_FILTER = f;
  document.querySelectorAll('.pill').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  render();
}

async function loadState() {
  const res = await fetch('/api/state');
  DATA = await res.json();
  render();
}

function render() {
  document.getElementById('ticketKey').innerText = DATA.plan.ticket;
  document.getElementById('featureTitle').innerText = DATA.plan.feature_name;
  const desc = DATA.plan.description || DATA.plan.context || '';
  if (desc) {
    document.getElementById('descRow').style.display = 'table-row';
    document.getElementById('featureDesc').innerText = desc;
  }

  if (!document.getElementById('urlInput').value) {
    document.getElementById('urlInput').value = DATA.state.target_url;
  }
  document.getElementById('connStatus').innerText = DATA.state.connected
    ? 'Chrome conectado em ' + DATA.state.target_url
    : 'Chrome ainda não conectado.';

  renderMatrix();
  const cases = DATA.plan.cases;
  const stMap = DATA.state.cases;
  let pass = 0, fail = 0, blk = 0;
  Object.values(stMap).forEach(s => {
    if (s.status === 'PASS') pass++;
    if (s.status === 'FAIL') fail++;
    if (s.status === 'BLOCKED') blk++;
  });
  const done = pass + fail + blk;
  document.getElementById('progressText').innerText =
    `${done} de ${cases.length} concluídos · ${pass} aprovados · ${fail} reprovados · ${blk} bloqueados`;

  const grid = document.getElementById('cardsGrid');
  grid.innerHTML = '';

  cases.forEach(c => {
    const st = stMap[c.id];
    if (CURRENT_FILTER !== 'ALL' && st.status !== CURRENT_FILTER) return;
    if (EDITING[c.id]) { grid.innerHTML += renderEditCard(c, st); return; }

    const stepCounts = {};
    st.evidences.forEach(ev => {
      if (ev.step) stepCounts[ev.step] = (stepCounts[ev.step] || 0) + 1;
    });

    const rowsHtml = c.steps.map((raw, i) => {
      const stepNum = i + 1;
      const p = parseStep(raw);
      const cnt = stepCounts[stepNum] || 0;
      const badge = cnt ? `<div><span class="step-ev-badge">📷 ${cnt}</span></div>` : '';
      return `
        <tr data-step="${stepNum}">
          <td class="col-num">${stepNum}</td>
          <td class="col-act">${esc(p.action)}</td>
          <td class="col-dat">${esc(p.data)}</td>
          <td class="col-exp">${esc(p.expected)}</td>
          <td class="col-ev">
            <div class="step-ev-actions">
              <button class="btn-step-mini" onclick="capture('${c.id}', ${stepNum})" title="Capturar print no Chrome vinculado ao Passo ${stepNum}">📷</button>
              <button class="btn-step-mini" onclick="pickFiles('${c.id}', ${stepNum})" title="Anexar arquivo de imagem ao Passo ${stepNum}">📎</button>
            </div>
            ${badge}
          </td>
        </tr>
      `;
    }).join('');

    const stepOptionsBase = c.steps.map((_, i) => `<option value="${i + 1}">Passo ${i + 1}</option>`).join('');

    const thumbs = st.evidences.map((ev, idx) => {
      const curStep = ev.step || '';
      const opts = `<option value="" ${curStep === '' ? 'selected' : ''}>Geral (sem passo)</option>` +
        c.steps.map((_, i) => `<option value="${i + 1}" ${curStep === (i + 1) ? 'selected' : ''}>Passo ${i + 1}</option>`).join('');
      return `
        <div class="ev-item">
          <img src="${ev.data_url}" onclick="openImageInNewTab('${ev.data_url}')" title="${esc(ev.filename)}" />
          <button class="ev-del" onclick="delEvidence('${esc(c.id)}', '${esc(ev.filename)}')" title="Excluir evidência">✕</button>
          <div class="ev-meta">
            <select onchange="updateEvidenceMeta('${esc(c.id)}', '${esc(ev.filename)}', this.value, null)" title="Vincular print a um passo">
              ${opts}
            </select>
            <input type="text" placeholder="Legenda do print (ex: Modal aberto)..." value="${esc(ev.caption || '')}" onchange="updateEvidenceMeta('${esc(c.id)}', '${esc(ev.filename)}', null, this.value)" />
          </div>
        </div>
      `;
    }).join('');

    const staleHtml = st.stale ? `
        <div class="stale-box">
          <span>⚠ Este caso mudou desde a última execução registrada (${esc(st.status)}). O resultado ainda vale?</span>
          <button onclick="resolveStale('${esc(c.id)}', 'keep')">Manter resultado</button>
          <button onclick="resolveStale('${esc(c.id)}', 'reset')">Resetar para pendente</button>
        </div>` : '';
    const noticeHtml = (DATA.edit_notices || []).includes(c.id)
      ? '<div class="stale-box"><span>ℹ️ O plano foi regerado e a sua edição manual anterior deste caso foi substituída (ela continua guardada no arquivo de edições do ticket).</span></div>' : '';
    const coversHtml = (c.covers && c.covers.length)
      ? `<span><strong>Cobre:</strong> ${esc(c.covers.join(', '))}</span>` : '';

    grid.innerHTML += `
      <div class="card" data-tc="${c.id}">
        <div class="card-top">
          <span><span class="tc-tag">${esc(c.id)}</span>${c.edited_at ? '<span class="edited-tag" title="Editado em ' + esc(c.edited_at) + '">✎ editado</span>' : ''}</span>
          <span><button class="btn-edit" onclick="startEdit('${esc(c.id)}')" title="Alterar título, passos e demais campos deste caso">✏️ Editar caso</button><span class="st-tag st-${st.status}">${st.status}</span></span>
        </div>
        <h3>${esc(c.title)}</h3>
        ${noticeHtml}
        ${staleHtml}
        <div class="meta-row">
          ${coversHtml}
          <span><strong>Objetivo:</strong> ${esc(c.objective)}</span>
          <span><strong>Pré-condições:</strong> ${esc(c.preconditions)}</span>
        </div>

        <table class="steps-table">
          <thead>
            <tr>
              <th style="width:42px;text-align:center;">#</th>
              <th>Passo / Ação</th>
              <th>Dado de Entrada</th>
              <th>Resultado Esperado</th>
              <th style="text-align:center;">Evidência</th>
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>

        <div class="expected-box">
          <strong>Resultado Final Esperado:</strong> ${esc(c.expected)}
        </div>

        <div class="bottom-controls">
          <textarea placeholder="Resultado obtido / observações..." onchange="saveNotes('${c.id}', this.value)">${esc(st.notes)}</textarea>
          <div class="actions">
            <button class="btn btn-cap" onclick="capture('${c.id}', null)">📷 Capturar geral</button>
            <button class="btn btn-att" onclick="pickFiles('${c.id}', null)" title="Selecione arquivos, cole com Ctrl+V (sobre o passo ou card) ou arraste imagens">📎 Anexar geral</button>
            <button class="btn btn-pass" onclick="setStatus('${c.id}', 'PASS')">PASS</button>
            <button class="btn btn-fail" onclick="setStatus('${c.id}', 'FAIL')">FAIL</button>
            <button class="btn btn-blk" onclick="setStatus('${c.id}', 'BLOCKED')">BLOCKED</button>
            <button class="btn btn-clr" onclick="setStatus('${c.id}', 'NOT_RUN')">Limpar</button>
          </div>
        </div>

        <div class="ev-list">
          ${st.evidences.length ? `Evidências (${st.evidences.length}) — passe o mouse sobre uma linha da tabela para colar (Ctrl+V) ou arraste o print direto para o passo:` : 'Evidências: Nenhuma captura ainda (use 📷/📎 na linha do passo ou cole com Ctrl+V sobre o passo desejado)'}
          <div class="ev-thumbs">${thumbs}</div>
        </div>
      </div>
    `;
  });
}

async function openChrome() {
  const url = document.getElementById('urlInput').value;
  document.getElementById('connStatus').innerText = 'Abrindo Chrome...';
  await api('/api/open', { url });
  loadState();
}

async function capture(tc_id, step = null) {
  await api('/api/screenshot', { tc_id, step });
  loadState();
}

// ---- Anexar prints sem Playwright: seletor de arquivos, Ctrl+V e arrastar/soltar ----
let ACTIVE_CASE = null;
let ACTIVE_STEP = null;

function setActiveTarget(tc_id, step = null) {
  ACTIVE_CASE = tc_id;
  ACTIVE_STEP = step;
  document.querySelectorAll('.card.active-case').forEach(e => e.classList.remove('active-case'));
  document.querySelectorAll('tr.active-step').forEach(e => e.classList.remove('active-step'));
  const card = document.querySelector(`.card[data-tc="${tc_id}"]`);
  if (card) {
    card.classList.add('active-case');
    if (step) {
      const row = card.querySelector(`tr[data-step="${step}"]`);
      if (row) row.classList.add('active-step');
    }
  }
}

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(r.error);
    r.readAsDataURL(file);
  });
}

async function uploadImages(tc_id, files, step = null) {
  const imgs = Array.from(files).filter(f => f && f.type && f.type.startsWith('image/'));
  if (!imgs.length) { alert('Nenhuma imagem encontrada (PNG, JPG, GIF ou WEBP).'); return; }
  for (const f of imgs) {
    const data_url = await readAsDataUrl(f);
    const d = await api('/api/upload-evidence', { tc_id, step, data_url, name: f.name || '' });
    if (!d.ok) break;
  }
  await loadState();
  setActiveTarget(tc_id, step);
}

function pickFiles(tc_id, step = null) {
  const inp = document.createElement('input');
  inp.type = 'file';
  inp.accept = 'image/*';
  inp.multiple = true;
  inp.onchange = () => uploadImages(tc_id, inp.files, step);
  inp.click();
}

document.addEventListener('mouseover', e => {
  const card = e.target.closest && e.target.closest('.card[data-tc]');
  if (!card) return;
  const row = e.target.closest && e.target.closest('tr[data-step]');
  const step = row ? parseInt(row.dataset.step, 10) : null;
  if (card.dataset.tc !== ACTIVE_CASE || step !== ACTIVE_STEP) {
    setActiveTarget(card.dataset.tc, step);
  }
});
document.addEventListener('focusin', e => {
  const card = e.target.closest && e.target.closest('.card[data-tc]');
  if (!card) return;
  const row = e.target.closest && e.target.closest('tr[data-step]');
  const step = row ? parseInt(row.dataset.step, 10) : null;
  setActiveTarget(card.dataset.tc, step);
});

document.addEventListener('paste', e => {
  const items = Array.from((e.clipboardData && e.clipboardData.items) || []);
  const files = items.filter(i => i.kind === 'file' && i.type.startsWith('image/')).map(i => i.getAsFile());
  if (!files.length) return; // texto colado segue o fluxo normal
  e.preventDefault();
  if (!ACTIVE_CASE) { alert('Passe o mouse ou clique no passo/card do caso de teste antes de colar o print.'); return; }
  uploadImages(ACTIVE_CASE, files, ACTIVE_STEP);
});

document.addEventListener('dragover', e => {
  const card = e.target.closest && e.target.closest('.card[data-tc]');
  if (!card) return;
  e.preventDefault();
  card.classList.add('drop-over');
  document.querySelectorAll('tr.step-drop-over').forEach(r => r.classList.remove('step-drop-over'));
  const row = e.target.closest && e.target.closest('tr[data-step]');
  if (row) row.classList.add('step-drop-over');
});
document.addEventListener('dragleave', e => {
  const row = e.target.closest && e.target.closest('tr[data-step]');
  if (row) row.classList.remove('step-drop-over');
  const card = e.target.closest && e.target.closest('.card[data-tc]');
  if (card && !card.contains(e.relatedTarget)) card.classList.remove('drop-over');
});
document.addEventListener('drop', e => {
  const card = e.target.closest && e.target.closest('.card[data-tc]');
  if (!card) return;
  e.preventDefault();
  card.classList.remove('drop-over');
  document.querySelectorAll('tr.step-drop-over').forEach(r => r.classList.remove('step-drop-over'));
  const row = e.target.closest && e.target.closest('tr[data-step]');
  const step = row ? parseInt(row.dataset.step, 10) : null;
  uploadImages(card.dataset.tc, e.dataTransfer.files, step);
});

async function setStatus(tc_id, status) {
  await api('/api/update', { tc_id, status });
  loadState();
}

async function saveNotes(tc_id, notes) {
  await api('/api/update', { tc_id, notes });
}

async function updateEvidenceMeta(tc_id, filename, step, caption) {
  const payload = { tc_id, filename };
  if (step !== null) payload.step = step === '' ? null : parseInt(step, 10);
  if (caption !== null) payload.caption = caption;
  await api('/api/update-evidence', payload);
  if (step !== null) loadState();
}

async function delEvidence(tc_id, filename) {
  await api('/api/delete-evidence', { tc_id, filename });
  loadState();
}

async function resolveStale(tc_id, action) {
  await api('/api/resolve-stale', { tc_id, action });
  loadState();
}

loadState();
</script>
</body>
</html>"""


PORT = int(os.environ.get("QA_RUNNER_PORT", "8765"))
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
MAX_BODY_BYTES = 30 * 1024 * 1024


class ApiError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def _get_case(body):
    tc = STATE["cases"].get(body.get("tc_id"))
    if tc is None:
        raise ApiError("Caso de teste inválido.")
    return tc


def _find_evidence(tc, body):
    """Localiza a evidência pelo nome do arquivo (estável), não pelo índice (muda com exclusões concorrentes)."""
    fname = body.get("filename")
    for ev in tc["evidences"]:
        if ev["filename"] == fname:
            return ev
    raise ApiError("Evidência não encontrada (a tela pode estar desatualizada).", 404)


def _revalidate_flag(tc, case):
    """Depois de mudar o conteúdo de um caso: se já havia resultado/prints/notas, pede revalidação ao QA."""
    new_fp = case_fingerprint(case)
    has_result = tc["status"] != "NOT_RUN" or tc["evidences"] or tc["notes"]
    if has_result:
        tc["stale"] = new_fp != tc["fingerprint"]
    else:
        tc["fingerprint"] = new_fp
        tc["stale"] = False


def edit_case(body):
    """Edita título, objetivo, pré-condições, resultado final, requisitos cobertos e passos de um caso.
    Cada passo enviado traz 'orig' (posição original, 1-based, ou null se for novo) para remapear os prints."""
    tc = _get_case(body)
    case = _case_by_id(body["tc_id"])
    title = str(body.get("title", "")).strip()
    if not title:
        raise ApiError("O título do caso não pode ficar vazio.")
    raw_steps = body.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ApiError("O caso precisa ter pelo menos um passo.")

    old_len = len(case["steps"])
    new_steps, mapping, used = [], {}, set()
    for pos, st in enumerate(raw_steps, 1):
        if not isinstance(st, dict):
            raise ApiError(f"Passo {pos} inválido.")
        action, expected = str(st.get("action", "")).strip(), str(st.get("expected", "")).strip()
        if not action or not expected:
            raise ApiError(f"Passo {pos}: preencha a ação e o resultado esperado.")
        new_steps.append({"action": action, "data": str(st.get("data", "")).strip() or "—", "expected": expected})
        orig = _normalize_step(st.get("orig"))
        if orig and orig <= old_len and orig not in used:
            mapping[orig] = pos
            used.add(orig)

    covers = body.get("covers", case.get("covers", []))
    if isinstance(covers, str):
        covers = [x.strip() for x in re.split(r"[,\s;]+", covers) if x.strip()]
    covers = list(dict.fromkeys(str(x).strip() for x in covers if str(x).strip()))
    known = {str(r.get("id", "")).strip() for r in PLAN_DATA.get("requirements", [])}
    if known:
        unknown = [x for x in covers if x not in known]
        if unknown:
            raise ApiError(f"Requisito(s) inexistente(s) no plano: {', '.join(unknown)}.")

    cid = body["tc_id"]
    if cid not in EDITS:  # guarda o original gerado (uma vez) para "Restaurar original"
        EDITS[cid] = {
            "base_fp": case_fingerprint(case),
            "base_case": {k: case.get(k) for k in EDIT_FIELDS if k in case},
        }
    # prints vinculados a passo: seguem o passo para a nova posição; passo removido => "Geral"
    for ev in tc["evidences"]:
        if ev.get("step"):
            ev["step"] = mapping.get(ev["step"])

    case["title"] = title
    case["objective"] = str(body.get("objective", "")).strip()
    case["preconditions"] = str(body.get("preconditions", "")).strip()
    case["expected"] = str(body.get("expected", "")).strip()
    case["covers"] = covers
    case["steps"] = new_steps
    case["edited_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    EDITS[cid]["case"] = {k: case[k] for k in EDIT_FIELDS}
    EDITS[cid]["edited_at"] = case["edited_at"]
    EDIT_NOTICES.discard(cid)
    _revalidate_flag(tc, case)
    save_edits()


def restore_case(body):
    """Volta o caso ao conteúdo gerado pela skill. Prints vinculados a passos voltam para 'Geral'."""
    tc = _get_case(body)
    cid = body["tc_id"]
    e = EDITS.get(cid)
    if not e or "base_case" not in e:
        raise ApiError("Este caso não tem edição manual para restaurar.")
    case = _case_by_id(cid)
    for k, v in e["base_case"].items():
        case[k] = v
    case.pop("edited_at", None)
    for ev in tc["evidences"]:
        ev["step"] = None
    del EDITS[cid]
    _revalidate_flag(tc, case)
    save_edits()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code, content, ctype="application/json", extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype != "application/pdf" else ctype)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(content.encode("utf-8") if isinstance(content, str) else content)

    def _send_json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _guard(self):
        """Bloqueia DNS rebinding (Host) e CSRF vindo de outros sites (Origin)."""
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            self._send_json(403, {"ok": False, "error": "Host não permitido."})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            self._send_json(403, {"ok": False, "error": "Origem não permitida."})
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        try:
            if self.path == "/":
                self._send(200, UI_HTML, "text/html")
            elif self.path == "/api/state":
                with SAVE_LOCK:
                    self._send(200, json.dumps({"plan": PLAN_DATA, "state": STATE, "matrix": requirements_matrix(), "edit_notices": sorted(EDIT_NOTICES)}))
            elif self.path == "/report":
                with SAVE_LOCK:
                    report_html = build_report_html()
                with open(_report_paths()[0], "w", encoding="utf-8") as f:
                    f.write(report_html)
                self._send(200, report_html, "text/html")
            elif self.path == "/report.pdf":
                pdf_path, err = render_report_pdf()
                if err:
                    self._send_json(500, {"ok": False, "error": err})
                    return
                with open(pdf_path, "rb") as f:
                    data = f.read()
                self._send(200, data, "application/pdf", {"Content-Disposition": f'attachment; filename="{os.path.basename(pdf_path)}"'})
            else:
                self._send_json(404, {"ok": False, "error": "Rota não encontrada."})
        except Exception as e:  # nunca deixa a conexão pendurada
            self._send_json(500, {"ok": False, "error": f"Erro interno: {e}"})

    def do_POST(self):
        if not self._guard():
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_BODY_BYTES:
                raise ApiError("Requisição grande demais.", 413)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (ValueError, UnicodeDecodeError):
                raise ApiError("JSON inválido.")
            if not isinstance(body, dict):
                raise ApiError("Corpo da requisição deve ser um objeto JSON.")
            self._send_json(200, self._route_post(body))
        except ApiError as e:
            self._send_json(e.code, {"ok": False, "error": str(e)})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": f"Erro interno: {e}"})

    def _route_post(self, body):
        path = self.path
        if path == "/api/open":
            return run_pw("open", body)
        if path == "/api/screenshot":
            _get_case(body)
            body["step"] = _validate_evidence_step(_case_by_id(body["tc_id"]), body.get("step"))
            return run_pw("screenshot", body)
        if path == "/api/upload-evidence":
            return save_uploaded_evidence(body)
        if path == "/api/upload-jira":
            return upload_report_to_jira()

        with SAVE_LOCK:
            if path == "/api/update":
                tc = _get_case(body)
                if "status" in body:
                    if body["status"] not in VALID_STATUS:
                        raise ApiError(f"Status inválido: {body['status']!r}.")
                    tc["status"] = body["status"]
                    # Registrar um resultado agora é validar o conteúdo atual do caso.
                    tc["fingerprint"] = case_fingerprint(next(c for c in PLAN_DATA["cases"] if c["id"] == body["tc_id"]))
                    tc["stale"] = False
                if "notes" in body:
                    tc["notes"] = str(body["notes"])
            elif path == "/api/resolve-stale":
                tc = _get_case(body)
                case = next(c for c in PLAN_DATA["cases"] if c["id"] == body["tc_id"])
                if body.get("action") == "reset":
                    tc["status"] = "NOT_RUN"
                elif body.get("action") != "keep":
                    raise ApiError("Ação inválida (use 'keep' ou 'reset').")
                tc["fingerprint"] = case_fingerprint(case)
                tc["stale"] = False
            elif path == "/api/edit-case":
                edit_case(body)
            elif path == "/api/restore-case":
                restore_case(body)
            elif path == "/api/update-evidence":
                ev = _find_evidence(_get_case(body), body)
                if "step" in body:
                    ev["step"] = _validate_evidence_step(_case_by_id(body["tc_id"]), body["step"])
                if "caption" in body:
                    ev["caption"] = str(body["caption"]).strip()
            elif path == "/api/delete-evidence":
                tc = _get_case(body)
                ev = _find_evidence(tc, body)
                tc["evidences"].remove(ev)
                fpath = os.path.join(OUT_DIR, os.path.basename(ev["filename"]))
                if os.path.exists(fpath):
                    os.remove(fpath)
            else:
                raise ApiError("Rota não encontrada.", 404)
            save_state()
        return {"ok": True}


MAX_UPLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def save_uploaded_evidence(body):
    """Salva um print enviado pelo usuário (colado, arrastado ou escolhido) como evidência do caso."""
    tc_id = body.get("tc_id")
    if tc_id not in STATE["cases"]:
        return {"ok": False, "error": "Caso de teste inválido."}
    m = re.match(r"^data:(image/[a-zA-Z+.-]+);base64,(.+)$", body.get("data_url", ""), re.S)
    if not m or m.group(1).lower() not in ALLOWED_IMAGE_TYPES:
        return {"ok": False, "error": "Formato não suportado. Use PNG, JPG, GIF ou WEBP."}
    mime = m.group(1).lower()
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        return {"ok": False, "error": "Imagem inválida."}
    if len(raw) > MAX_UPLOAD_BYTES:
        return {"ok": False, "error": "Imagem maior que 15 MB."}

    step = _validate_evidence_step(_case_by_id(tc_id), body.get("step"))
    caption = str(body.get("caption", "")).strip()
    ext = ALLOWED_IMAGE_TYPES[mime]
    with SAVE_LOCK:
        fname, fpath = _next_evidence_filename(tc_id, ext, step=step)
        with open(fpath, "wb") as f:
            f.write(raw)
        b64 = base64.b64encode(raw).decode("ascii")
        ev = {
            "filename": fname,
            "step": step,
            "caption": caption,
            "data_url": f"data:{mime};base64,{b64}",
        }
        STATE["cases"][tc_id]["evidences"].append(ev)
        save_state()
    return {"ok": True, "evidence": {"filename": fname, "step": step, "caption": caption}}


def _report_paths():
    base = os.path.join(OUT_DIR, f"relatorio-testes-{SAFE_TICKET}")
    return base + ".html", base + ".pdf"


def render_report_pdf():
    """Gera o relatório (HTML + PDF) em disco e devolve o caminho do PDF."""
    html_path, pdf_path = _report_paths()
    with SAVE_LOCK:
        report_html = build_report_html()
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(report_html)
    res = run_pw("pdf", {"html": report_html, "path": pdf_path}, timeout=120)
    if not res or not res.get("ok"):
        return None, (res or {}).get("error", "Falha ao gerar o PDF.")
    return pdf_path, None


def _attach_to_jira(base, email, token, ticket, path):
    boundary = "----BoundaryQARunner7MA4YWxkTrZu0gW"
    with open(path, "rb") as f:
        file_bytes = f.read()
    filename = os.path.basename(path)
    payload = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    req = urllib.request.Request(
        f"{base}/rest/api/3/issue/{urllib.parse.quote(ticket)}/attachments",
        data=payload,
        headers={
            "Authorization": f"Basic {auth}",
            "X-Atlassian-Token": "no-check",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60):
            return None
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        return f"{ticket}: HTTP {e.code} {detail}".strip()
    except Exception as e:
        return f"{ticket}: {e}"


def upload_report_to_jira():
    """Anexa o relatório em PDF em cada ticket do plano (plano multi-ticket = um anexo por ticket)."""
    base = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not (base and email and token):
        return {"ok": False, "error": "Variáveis JIRA_BASE_URL, JIRA_EMAIL ou JIRA_API_TOKEN não configuradas."}
    if not TICKET_KEYS:
        return {"ok": False, "error": f"Não identifiquei nenhuma chave Jira em '{PLAN_DATA['ticket']}'. Informe 'ticket_keys' no plano."}

    pdf_path, err = render_report_pdf()
    if err:
        return {"ok": False, "error": "Não foi possível gerar o PDF: " + err}

    errors, done = [], []
    for key in TICKET_KEYS:
        e = _attach_to_jira(base, email, token, key, pdf_path)
        (errors if e else done).append(e or key)
    if errors:
        msg = "; ".join(errors)
        if done:
            msg = f"Anexado em {', '.join(done)}, mas falhou em: {msg}"
        return {"ok": False, "error": msg}
    return {"ok": True, "tickets": done, "size_kb": round(os.path.getsize(pdf_path) / 1024)}


if __name__ == "__main__":
    t = threading.Thread(target=playwright_worker, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"QA Evidence Runner rodando em http://127.0.0.1:{PORT}")
    webbrowser.open(f"http://127.0.0.1:{PORT}")
    server.serve_forever()
