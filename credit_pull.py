#!/usr/bin/env python3
"""신용융자 잔고(금융투자협회 FreeSIS)를 맥에서 받아 data 브랜치 data/credit.csv 로 올린다 (2026-12-02~).

왜: 금투협 FreeSIS가 Render(해외) 서버의 요청에 응답하지 않아(10초 시간 초과, 맥에선 0.1초) 종베 거래대금 표의
신용잔고·MDD·위기판 신용이 비었다. 서버는 금투협에 직접 먼저 묻고, 실패하면 이 CSV를 GitHub에서 읽는다.

사용:
    python3 credit_pull.py            # 최근 120일을 받아 기존 CSV에 합치고 push
    python3 credit_pull.py --full     # 2020-01-01부터 전부 다시 받음(처음 한 번)
    python3 credit_pull.py --dry-run  # 합친 결과만 보여 주고 push 하지 않음

CSV: date(YYYYMMDD), kospi, kosdaq — 단위 백만원(금투협 원자료 그대로). 같은 날짜는 새 값으로 덮어쓴다.
작업 디렉터리를 건드리지 않으려고 임시 git worktree 에서 data 브랜치를 수정한다(flowcheck_pull.py 와 같은 방식).
data 브랜치 push 는 Render 배포를 일으키지 않으므로 시간 제약이 없다.
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
COLS = ["date", "kospi", "kosdaq"]
FULL_START = datetime(2020, 1, 1)
RECENT_DAYS = 120


def git(*a, cwd=HERE, check=True):
    return subprocess.run(("git",) + a, cwd=cwd, check=check, capture_output=True, text=True)


def fetch_range(start, end):
    """server._kofia_credit_range 와 같은 요청. -> {YYYYMMDD: (kospi, kosdaq)} 백만원"""
    body = json.dumps({"dmSearch": {
        "tmpV40": "1000000", "tmpV41": "1", "tmpV1": "D",
        "tmpV45": start.strftime("%Y%m%d"), "tmpV46": end.strftime("%Y%m%d"),
        "OBJ_NM": "STATSCU0100000070BO",
    }}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        "Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
        "Referer": "https://freesis.kofia.or.kr/", "Origin": "https://freesis.kofia.or.kr",
    })
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read())
    out = {}
    for r in data.get("ds1") or []:
        try:
            out[str(r["TMPV1"])] = (int(r["TMPV3"]), int(r["TMPV4"]))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch(start, end):
    out, s = {}, start
    while s <= end:                       # 구간이 길면 응답이 잘려서 89일씩
        e = min(s + timedelta(days=89), end)
        out.update(fetch_range(s, e))
        s = e + timedelta(days=1)
    return out


def main():
    dry, full = "--dry-run" in sys.argv, "--full" in sys.argv
    today = datetime.now()
    got = fetch(FULL_START if full else today - timedelta(days=RECENT_DAYS), today)
    if not got:
        sys.exit("금투협에서 받은 값이 없습니다(사이트 변경?)")
    print("금투협 %d일 (마지막 %s)" % (len(got), max(got)))
    git("fetch", "origin", "data")
    wt = os.path.join(tempfile.mkdtemp(prefix="creditpull-"), "wt")
    git("worktree", "add", "--detach", wt, "origin/data")
    try:
        path = os.path.join(wt, "data", "credit.csv")
        rows = {}
        if os.path.exists(path):
            for r in csv.DictReader(open(path, encoding="utf-8")):
                rows[r["date"]] = (int(r["kospi"]), int(r["kosdaq"]))
        rows.update(got)
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(COLS)
            for d in sorted(rows):
                w.writerow([d, rows[d][0], rows[d][1]])
        git("add", "data/credit.csv", cwd=wt)
        if git("diff", "--cached", "--quiet", cwd=wt, check=False).returncode == 0:
            print("변경 없음 (%d일, 마지막 %s)" % (len(rows), max(rows)))
            return
        print("결과: %d일 (%s ~ %s)" % (len(rows), min(rows), max(rows)))
        if dry:
            print("--dry-run: push 하지 않음")
            return
        git("-c", "user.name=credit-pull", "-c", "user.email=credit-pull@users.noreply.github.com", "commit", "-m",
            "credit %s까지 (%d일)" % (max(rows), len(rows)), cwd=wt)
        git("push", "origin", "HEAD:data", cwd=wt)
        print("data 브랜치에 반영했습니다")
    finally:
        git("worktree", "remove", "--force", wt, check=False)


if __name__ == "__main__":
    main()
