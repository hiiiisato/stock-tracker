"""Project TDnet dividend revisions only onto a verified current share basis."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
import re
import zipfile

from financials_tdnet import _Summary
from review_rights import download


def forecast(raw: bytes, code: str, pub: str, day: str, doc: str, ledger: dict) -> list | None:
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        summaries = [f for f in archive.infolist() if f.filename.endswith("-ixbrl.htm")
                     and "rvdf-" in f.filename and f.file_size < 2_000_000]
        if len(summaries)!=1:
            return None
        summary = _Summary(archive.read(summaries[0]).decode("utf-8"))
    if summary.meta("SecuritiesCode") not in (code,code+"0") or pub>day:
        return None
    end=summary.meta("FiscalYearEnd")
    if not end or end<=day:
        return None
    amounts={}
    for (tag,ctx),fact in summary.facts.items():
        if tag!="DividendPerShare" or not ctx.startswith("CurrentYearDuration_") or "_CurrentMember_" not in ctx:
            continue
        if not ctx.endswith(("_ForecastMember","_ResultMember")):
            continue
        _,start,stop=summary.ctx[ctx]
        if stop!=end or not 359<=(date.fromisoformat(end)-date.fromisoformat(start)).days<=370:
            return None
        value=summary.val(("DividendPerShare",),ctx)
        if value is None:
            continue
        key=ctx.split("_")[1]
        if not 0<=value<1e6 or key in amounts and amounts[key]!=Decimal(str(value)):
            return None
        amounts[key]=Decimal(str(value))
    actions=[r for r in ledger.values() if r["code"]==code and r["status"]!="cancelled" and r["ex"]<=end and r["ex"]>pub]
    if any(r["ex"]>day or r["status"]!="confirmed" for r in actions):
        return None
    basis=pub
    if not actions and "AnnualMember" in amounts:
        annual=amounts["AnnualMember"]
    elif "AnnualMember" in amounts and len(actions)==1 and actions[0].get("revision")==doc:
        # A split announcement may already express both payments on the new basis.
        # Verify the annual amount against the pre-revision guidance and components.
        previous={summary.val((tag,),ctx) for tag,ctx in summary.facts if tag=="DividendPerShare"
                  and ctx.startswith("CurrentYearDuration_AnnualMember_") and "_PreviousMember_ForecastMember" in ctx}
        previous.discard(None)
        n,b=map(Decimal,actions[0]['ratio'])
        annual=amounts["AnnualMember"]
        if (len(previous)!=1 or Decimal(str(previous.pop()))*b!=annual*n
                or amounts.get('SecondQuarterMember',0)+amounts.get('YearEndMember',0)!=annual):
            return None
        basis=actions[0]["ex"]
    elif set(amounts)=={"SecondQuarterMember","YearEndMember"}:
        interim=amounts["SecondQuarterMember"]
        for event in actions:
            # Only a split after the interim record date is unambiguous here.
            gap=(date.fromisoformat(end)-date.fromisoformat(event["record"])).days
            if not 1<=gap<=180 or event["kind"]!="split":
                return None
            after,before=map(Decimal,event["ratio"])
            interim*=before/after
            basis=max(basis,event["ex"])
        annual=interim+amounts["YearEndMember"]
    else:
        return None
    return [float(annual),pub,end,doc,basis]


def revisions(items: list, day: str, ledger: dict, fetch=download) -> dict:
    targets={}
    for r in items:
        doc=r.get("revision")
        if doc and re.fullmatch(r"\d[0-9A-Z]{3}",r["code"]) and re.fullmatch("09[0-9]{16}",doc):
            targets.setdefault(r['code'],r)
    result={}
    for code,row in list(targets.items())[:24]:
        doc=row["revision"]
        for prefix in ("https://www.release.tdnet.info/inbs/",f"https://www2.jpx.co.jp/disc/{code}0/"):
            try:
                raw=fetch(prefix+doc+".zip")
                data=forecast(raw,code,row["pub"][:10],day,doc,ledger)
                if data is not None:
                    result[code]=data
                break
            except Exception:
                continue
    return result
