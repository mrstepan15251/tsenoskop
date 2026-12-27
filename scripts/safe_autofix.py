#!/usr/bin/env python3
"""Safe, no-cost Python formatting fixer. Opens a PR; never merges or touches production data."""
import os, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path
import requests

REPO=os.environ.get("GITHUB_REPOSITORY","mrstepan15251/tsenoskop")
TOKEN=os.environ["GITHUB_TOKEN"]
API="https://api.github.com"
HEAD={"Accept":"application/vnd.github+json","Authorization":f"Bearer {TOKEN}","X-GitHub-Api-Version":"2022-11-28"}

def gh(method,path,**kwargs):
    r=requests.request(method,API+path,headers=HEAD,timeout=40,**kwargs)
    if not r.ok: raise RuntimeError(f"GitHub API HTTP {r.status_code}: {r.text[:600]}")
    return r.json() if r.content else {}

def cmd(args,check=True):
    return subprocess.run(args,text=True,capture_output=True,check=check)

def summary(message):
    print(message)
    target=os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target,"a",encoding="utf-8") as f: f.write(message+"\n")

def main():
    prs=gh("GET",f"/repos/{REPO}/pulls",params={"state":"open","per_page":100})
    existing=[p for p in prs if (p.get("head") or {}).get("ref","").startswith("autofix/python-format-")]
    if existing:
        summary("## Безопасный автофикс\n\nУже открыт PR с форматированием: "+", ".join(f"[#{p['number']}]({p['html_url']})" for p in existing)+". Дубликат не создавался.")
        return 0
    files=sorted(str(p) for p in Path("scripts").glob("*.py"))
    if not files:
        summary("## Безопасный автофикс\n\nPython-файлы в scripts/ не найдены.")
        return 0
    selected=None
    for filename in files:
        check=cmd(["ruff","format","--check",filename],check=False)
        if check.returncode == 0: continue
        if check.returncode != 1:
            summary(f"## Безопасный автофикс\n\nRuff не смог проверить {filename}:\n\n{(check.stderr or check.stdout)[-1500:]}")
            return 1
        fix=cmd(["ruff","format",filename],check=False)
        if fix.returncode != 0:
            summary(f"## Безопасный автофикс\n\nНе удалось безопасно отформатировать {filename}:\n\n{(fix.stderr or fix.stdout)[-1500:]}")
            return 1
        changed=cmd(["git","diff","--name-only"]).stdout.splitlines()
        if changed != [filename] or not (filename.startswith("scripts/") and filename.endswith(".py") and filename.count("/") == 1):
            cmd(["git","checkout","--","."])
            raise RuntimeError(f"Изменён неожиданный набор файлов: {changed}")
        syntax=cmd([sys.executable,"-m","py_compile",filename],check=False)
        whitespace=cmd(["git","diff","--check"],check=False)
        formatted=cmd(["ruff","format","--check",filename],check=False)
        if syntax.returncode or whitespace.returncode or formatted.returncode:
            cmd(["git","checkout","--",filename])
            summary(f"## Безопасный автофикс\n\nИзменение {filename} отменено: не прошли контрольные проверки.")
            return 1
        selected=filename
        break
    if not selected:
        summary("## Безопасный автофикс\n\nВсе Python-файлы уже соответствуют форматированию Ruff. Изменения не нужны.")
        return 0
    run_id=os.environ.get("GITHUB_RUN_ID","manual")
    branch="autofix/python-format-"+datetime.now(timezone.utc).strftime("%Y%m%d")+"-"+run_id
    cmd(["git","config","user.name","github-actions[bot]"])
    cmd(["git","config","user.email","41898282+github-actions[bot]@users.noreply.github.com"])
    cmd(["git","checkout","-b",branch])
    cmd(["git","add",selected])
    cmd(["git","commit","-m",f"Apply safe Ruff formatting to {selected}"])
    cmd(["git","push","--set-upstream","origin",branch])
    body=("## Что исправлено\n\n"+f"Применено только форматирование Ruff к {selected}. Логика программы не должна меняться.\n\n"
      "## Проверки\n- ruff format --check\n"+f"- python -m py_compile {selected}\n- git diff --check\n\n"
      "## Безопасность\n- Изменён ровно один файл scripts/*.py.\n- База, цены, фиды, секреты и импортные workflow не менялись.\n- PR черновой, автоматического слияния нет.")
    pr=gh("POST",f"/repos/{REPO}/pulls",json={"title":f"Безопасное форматирование Python: {selected}","head":branch,"base":"main","body":body,"draft":True})
    summary(f"## Безопасный автофикс\n\nСоздан черновик PR [#{pr['number']}]({pr['html_url']}). Изменён один файл: {selected}.")
    return 0

if __name__=="__main__":
    try: sys.exit(main())
    except Exception as exc:
        print(f"Autofix failed: {type(exc).__name__}: {exc}",file=sys.stderr)
        sys.exit(2)
