#!/usr/bin/env python3
"""Deterministic no-cost repository auditor. It never edits code or production data."""
import json, os, re, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
import requests

REPO=os.environ.get("GITHUB_REPOSITORY","mrstepan15251/tsenoskop")
TOKEN=os.environ["GITHUB_TOKEN"]
TITLE="Автоматический аудит кода «Ценоскопа»: обнаружены проблемы"
HEAD={"Accept":"application/vnd.github+json","Authorization":f"Bearer {TOKEN}","X-GitHub-Api-Version":"2022-11-28"}

def gh(method,path,**kwargs):
    r=requests.request(method,"https://api.github.com"+path,headers=HEAD,timeout=40,**kwargs)
    if not r.ok: raise RuntimeError(f"GitHub API HTTP {r.status_code}: {r.text[:500]}")
    return r.json() if r.content else {}

def check_js():
    p=Path("index.html")
    if not p.exists(): return ("JavaScript index.html",False,"index.html отсутствует")
    blocks=re.findall(r"<script(?:\s[^>]*)?>(.*?)</script\s*>",p.read_text(encoding="utf-8"),re.I|re.S)
    errors=[]
    for n,code in enumerate(blocks,1):
        if not code.strip(): continue
        with tempfile.NamedTemporaryFile("w",encoding="utf-8",suffix=".js",delete=False) as f:
            f.write(code); name=f.name
        try:
            r=subprocess.run(["node","--check",name],capture_output=True,text=True)
            if r.returncode: errors.append(f"блок {n}: {(r.stderr or r.stdout)[-700:]}")
        finally: Path(name).unlink(missing_ok=True)
    return ("Синтаксис JavaScript",not errors,"\n".join(errors) if errors else f"Проверено блоков: {len(blocks)}")

def audit():
    out=[]
    required=["index.html","README.md","scripts/biggeek_import.py","scripts/catalog_agent.py","scripts/store_discovery.py",
      ".github/workflows/biggeek-feed-import.yml",".github/workflows/catalog-agent.yml",".github/workflows/store-discovery.yml"]
    missing=[x for x in required if not Path(x).is_file()]
    out.append(("Обязательные файлы",not missing,", ".join(missing) if missing else f"Все {len(required)} файлов на месте"))
    py=sorted(Path("scripts").glob("*.py"))
    if py:
        r=subprocess.run([sys.executable,"-m","py_compile",*map(str,py)],capture_output=True,text=True)
        out.append((f"Синтаксис Python ({len(py)} файлов)",r.returncode==0,(r.stderr or r.stdout)[-1200:] or "Ошибок синтаксиса нет"))
    else: out.append(("Скрипты Python",False,"Нет файлов scripts/*.py"))
    out.append(check_js())
    markers={"История цен":("index.html","price_history"),"BIGGEEK streaming":("scripts/biggeek_import.py","iterparse"),
      "Мониторинг каталога":("scripts/catalog_agent.py","ISSUE_TITLE"),"Сканер магазинов":("scripts/store_discovery.py","STORE_TIERS")}
    for label,(file,marker) in markers.items():
        content=Path(file).read_text(encoding="utf-8") if Path(file).is_file() else ""
        out.append((label,marker in content,f"Маркер {marker} найден" if marker in content else f"Нет маркера {marker} в {file}"))
    for file in required[-3:]:
        content=Path(file).read_text(encoding="utf-8") if Path(file).is_file() else ""
        ok="schedule:" in content and "cron:" in content
        out.append((f"Расписание {file}",ok,"cron найден" if ok else "cron не найден"))
    return out

def main():
    checks=audit(); failed=[x for x in checks if not x[1]]
    issues=gh("GET",f"/repos/{REPO}/issues",params={"state":"open","per_page":100})
    current=next((x for x in issues if x.get("title")==TITLE and "pull_request" not in x),None)
    now=datetime.now(timezone.utc).isoformat()
    if failed:
        body=("Аудит выполняется без платного ИИ API. Код и база данных автоматически не изменяются.\n\n"
          f"Проверено UTC: {now}\n\n## Проблемы\n"+
          "\n".join(f"- **{n}**: {d}" for n,_,d in failed)+
          "\n\n## Все проверки\n"+"\n".join(f"- {'✅' if ok else '❌'} {n}: {d}" for n,ok,d in checks)+
          "\n\nАгент только диагностирует. Изменения требуют отдельной проверки.")
        if current: gh("PATCH",f"/repos/{REPO}/issues/{current['number']}",json={"body":body}); status=f"обновлена задача #{current['number']}"
        else:
            item=gh("POST",f"/repos/{REPO}/issues",json={"title":TITLE,"body":body}); status=f"создана задача #{item['number']}"
    elif current:
        gh("PATCH",f"/repos/{REPO}/issues/{current['number']}",json={"state":"closed","state_reason":"completed","body":current.get("body","")+f"\n\nПроверка {now}: все проверки пройдены."})
        status=f"задача #{current['number']} закрыта"
    else: status="проблем не обнаружено"
    passed=sum(x[1] for x in checks)
    print(json.dumps({"mode":"no_paid_api","passed":passed,"total":len(checks),"checks":[{"name":n,"passed":ok,"details":d} for n,ok,d in checks],"github":status},ensure_ascii=False,indent=2))
    summary=os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary,"a",encoding="utf-8") as f:
            f.write(f"# Аудит «Ценоскопа»\n\n{passed}/{len(checks)} проверок пройдено. GitHub: {status}\n\n")
            for n,ok,d in checks: f.write(f"- {'✅' if ok else '❌'} **{n}** — {d}\n")
    return 1 if failed else 0

if __name__=="__main__":
    try: sys.exit(main())
    except Exception as e: print(f"Auditor failed: {type(e).__name__}: {e}",file=sys.stderr); sys.exit(2)
