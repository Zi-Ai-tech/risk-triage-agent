from pathlib import Path

# ── 1. Patch case.html form section ────────────────────────────────────────
tpl_path = Path("app/templates/case.html")
tpl = tpl_path.read_text(encoding="utf-8")

form_start = tpl.find('      <form method="post" action="/dashboard/case/{{ case.application_id }}/decide"')
if form_start == -1:
    raise SystemExit("form start not found in case.html")
form_end = tpl.find('      </form>', form_start)
if form_end == -1:
    raise SystemExit("form end not found in case.html")
form_end += len('      </form>')

new_form = '''      {% if error %}
      <div class="mb-4 rounded-md border border-red-800 bg-red-950/50 px-3 py-2 text-sm text-red-300">
        {{ error }}
      </div>
      {% endif %}

      <form method="post" action="/dashboard/case/{{ case.application_id }}/decide" class="space-y-4">
        <div>
          <label class="block text-xs font-medium text-slate-400 mb-1" for="reason_code">Reason code</label>
          <select id="reason_code" name="reason_code" required
                  class="w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-200">
            <optgroup label="Approval reasons">
              {% for code, label in approval_codes %}
              <option value="{{ code }}">{{ label }}</option>
              {% endfor %}
            </optgroup>
            <optgroup label="Rejection reasons">
              {% for code, label in rejection_codes %}
              <option value="{{ code }}">{{ label }}</option>
              {% endfor %}
            </optgroup>
          </select>
        </div>

        <div>
          <label class="block text-xs font-medium text-slate-400 mb-1" for="notes">Notes (min 10 chars)</label>
          <textarea id="notes" name="notes" rows="5" required minlength="10" maxlength="2000"
                    class="w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-200 focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500"
                    placeholder="Reasoning for this decision..."></textarea>
        </div>

        <div class="grid grid-cols-2 gap-2">
          <button type="submit" name="decision" value="human_approved"
                  class="rounded-md bg-emerald-600 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-500">
            Approve
          </button>
          <button type="submit" name="decision" value="human_rejected"
                  class="rounded-md bg-red-600 px-3 py-2 text-sm font-medium text-white hover:bg-red-500">
            Reject
          </button>
        </div>
      </form>'''

tpl = tpl[:form_start] + new_form + tpl[form_end:]
tpl_path.write_text(tpl, encoding="utf-8")
print(f"case.html patched. size={tpl_path.stat().st_size}")
print(f"  approval submit: {'value=\"human_approved\"' in tpl}")
print(f"  rejection submit: {'value=\"human_rejected\"' in tpl}")
print(f"  error banner: {'{% if error %}' in tpl}")

# ── 2. Patch dashboard.py ──────────────────────────────────────────────────
dash_path = Path("app/dashboard.py")
dash = dash_path.read_text(encoding="utf-8")

# 2a. case_view signature — add error param
old_cv_sig = '''def case_view(
    request: Request,
    app_id: UUID,
    db: Session = Depends(get_db),
) -> HTMLResponse:'''
new_cv_sig = '''def case_view(
    request: Request,
    app_id: UUID,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:'''
if old_cv_sig not in dash:
    raise SystemExit("case_view signature not found")
dash = dash.replace(old_cv_sig, new_cv_sig, 1)

# 2b. case_view return dict — pass error to template
old_cv_ret = '''            "approval_codes": APPROVAL_CODES,
            "rejection_codes": REJECTION_CODES,
        },
    )'''
new_cv_ret = '''            "approval_codes": APPROVAL_CODES,
            "rejection_codes": REJECTION_CODES,
            "error": error,
        },
    )'''
if old_cv_ret not in dash:
    raise SystemExit("case_view return dict not found")
dash = dash.replace(old_cv_ret, new_cv_ret, 1)

# 2c. case_decide validation — redirect back to form on error
old_validation = '''    if decision not in {"human_approved", "human_rejected"}:
        raise NotLoggedIn(f"/dashboard/case/{app_id}")

    valid_codes = {c for c, _ in APPROVAL_CODES} | {c for c, _ in REJECTION_CODES}
    if reason_code not in valid_codes:
        raise NotLoggedIn(f"/dashboard/case/{app_id}")

    if len(notes.strip()) < 10:
        raise NotLoggedIn(f"/dashboard/case/{app_id}")
'''
new_validation = '''    approval_codes = {c for c, _ in APPROVAL_CODES}
    rejection_codes = {c for c, _ in REJECTION_CODES}

    if decision not in {"human_approved", "human_rejected"}:
        return RedirectResponse(url=f"/dashboard/case/{app_id}?error=Invalid+decision", status_code=303)
    if decision == "human_approved" and reason_code not in approval_codes:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Reason+code+must+be+an+approval+reason",
            status_code=303,
        )
    if decision == "human_rejected" and reason_code not in rejection_codes:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Reason+code+must+be+a+rejection+reason",
            status_code=303,
        )
    if len(notes.strip()) < 10:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Notes+must+be+at+least+10+characters",
            status_code=303,
        )
'''
if old_validation not in dash:
    raise SystemExit("case_decide validation block not found")
dash = dash.replace(old_validation, new_validation, 1)

dash_path.write_text(dash, encoding="utf-8")
print()
print(f"dashboard.py patched. size={dash_path.stat().st_size}")
print(f"  case_view has error param: {'error: str | None = None,' in dash}")
print(f"  case_decide redirects on error: {'?error=Invalid+decision' in dash}")