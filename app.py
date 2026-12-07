import calendar
import base64
import io
import json
import os
import random
import re
import tempfile
import zlib
from datetime import date

import pandas as pd
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import streamlit as st
import streamlit.components.v1 as components
from pathlib import Path
from fpdf import FPDF

st.set_page_config(page_title="Loan Agreement Generator", page_icon="📄", layout="centered")

SIGNATURE_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
html,body{margin:0;padding:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
#wrap{padding:2px}
canvas{display:block;width:100%;height:180px;border:2px dashed #f59a1b;border-radius:6px;background:#fff;touch-action:none;cursor:crosshair;box-sizing:border-box}
.bar{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:6px;font-size:13px;color:#7a8799}
button{font:inherit;font-size:13px;padding:5px 14px;border-radius:4px;border:1px solid #9aa6b8;background:transparent;color:inherit;cursor:pointer}
button:focus-visible{outline:3px solid #f59a1b}
</style></head>
<body><div id="wrap"><canvas id="c"></canvas>
<div class="bar"><span id="hint">Sign above with your finger or mouse</span><button id="clr" type="button">Clear</button></div></div>
<script>
(function(){
function post(m){m.isStreamlitMessage=true;window.parent.postMessage(m,"*");}
var cv=document.getElementById("c"),ctx=cv.getContext("2d"),hint=document.getElementById("hint");
var drawing=false,dirty=false,lastW=0;
function fit(){post({type:"streamlit:setFrameHeight",height:document.body.scrollHeight+6});}
function size(){
  var r=cv.getBoundingClientRect(),d=Math.min(window.devicePixelRatio||1,2);
  cv.width=Math.round(r.width*d);cv.height=Math.round(r.height*d);
  ctx.setTransform(d,0,0,d,0,0);ctx.lineWidth=2.4;ctx.lineCap="round";ctx.lineJoin="round";ctx.strokeStyle="#0c1b33";
  lastW=r.width;
}
function pos(e){var r=cv.getBoundingClientRect();return {x:e.clientX-r.left,y:e.clientY-r.top};}
function send(v){post({type:"streamlit:setComponentValue",value:v,dataType:"json"});}
function exportPng(){
  var o=document.createElement("canvas");o.width=cv.width;o.height=cv.height;
  var c=o.getContext("2d");c.fillStyle="#fff";c.fillRect(0,0,o.width,o.height);c.drawImage(cv,0,0);
  return o.toDataURL("image/png");
}
cv.addEventListener("pointerdown",function(e){
  e.preventDefault();cv.setPointerCapture(e.pointerId);drawing=true;
  var p=pos(e);ctx.beginPath();ctx.moveTo(p.x,p.y);ctx.lineTo(p.x+0.01,p.y+0.01);ctx.stroke();
});
cv.addEventListener("pointermove",function(e){
  if(!drawing)return;e.preventDefault();var p=pos(e);ctx.lineTo(p.x,p.y);ctx.stroke();ctx.beginPath();ctx.moveTo(p.x,p.y);
});
function up(){
  if(!drawing)return;drawing=false;dirty=true;hint.textContent="Signature captured. Draw again or press Clear to redo.";send(exportPng());
}
cv.addEventListener("pointerup",up);cv.addEventListener("pointercancel",up);
document.getElementById("clr").addEventListener("click",function(){
  ctx.save();ctx.setTransform(1,0,0,1,0,0);ctx.clearRect(0,0,cv.width,cv.height);ctx.restore();
  dirty=false;hint.textContent="Sign above with your finger or mouse";send(null);
});
window.addEventListener("message",function(e){
  if(e.data&&e.data.type==="streamlit:render"){
    if(Math.abs(cv.getBoundingClientRect().width-lastW)>2){size();if(dirty){dirty=false;send(null);}}
    fit();
  }
});
window.addEventListener("resize",function(){if(Math.abs(cv.getBoundingClientRect().width-lastW)>2){size();if(dirty){dirty=false;hint.textContent="Sign above with your finger or mouse";send(null);}}});
size();
post({type:"streamlit:componentReady",apiVersion:1});fit();
})();
</script></body></html>
"""

_sig_dir = Path(tempfile.gettempdir()) / "signature_pad_v1"
_sig_dir.mkdir(parents=True, exist_ok=True)
(_sig_dir / "index.html").write_text(SIGNATURE_HTML, encoding="utf-8")
sig_pad = components.declare_component("signature_pad", path=str(_sig_dir))

NAVY = (12, 27, 51)
AMBER = (245, 154, 27)
FEE_RATE = 0.025
ANNUAL_RATE = 0.08


def add_months(d, n):
    y = d.year + (d.month - 1 + n) // 12
    m = (d.month - 1 + n) % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def money(x):
    return f"${x:,.2f}"


def solve_apr(net, payments):
    """Newton-Raphson on the monthly rate for the actual payment stream; APR = monthly rate x 12."""
    i = 0.01
    for _ in range(200):
        f = sum(p / (1 + i) ** k for k, p in enumerate(payments, 1)) - net
        df = sum(-k * p / (1 + i) ** (k + 1) for k, p in enumerate(payments, 1))
        nxt = i - f / df
        if abs(nxt - i) < 1e-14:
            i = nxt
            break
        i = nxt
    return i * 12


def build(principal, months, first, rate=ANNUAL_RATE, method="reducing"):
    fee = principal * FEE_RATE
    net = principal - fee
    rows = []
    if method == "flat":
        interest = principal * rate * months / 12
        emi = (principal + interest) / months
        bal = principal + interest
        for k in range(months):
            bal = max(bal - emi, 0.0)
            if abs(bal) < 1e-9:
                bal = 0.0
            rows.append([k + 1, add_months(first, k).strftime("%b %d, %Y"), emi, principal / months, interest / months, bal])
    else:
        i = rate / 12
        emi = principal / months if i == 0 else principal * i / (1 - (1 + i) ** -months)
        bal, interest = principal, 0.0
        for k in range(months):
            it = bal * i
            pr = emi - it
            bal = max(bal - pr, 0.0)
            if abs(bal) < 1e-9:
                bal = 0.0
            interest += it
            rows.append([k + 1, add_months(first, k).strftime("%b %d, %Y"), emi, pr, it, bal])
    total = emi * months
    apr = solve_apr(net, [emi] * months)
    r = dict(method=method, rate=rate, fee=fee, interest=interest, emi=emi, net=net, apr=apr, total=total,
             finance_charge=interest + fee, total_cost=total + fee, last=add_months(first, months - 1))
    return r, rows


TERMS = [
    ("Promise to pay", "The Borrower promises to pay the Lender the Total of Payments shown in this Agreement in equal monthly installments on the due dates in the Payment Schedule."),
    ("Processing fee", "A one-time administrative processing fee is included in the financing and is deducted from the loan proceeds. It is part of the finance charge and is not refundable once funds are released."),
    ("Interest", "INTEREST_TEXT"),
    ("Credit evaluation and repayment capacity", "The Lender may review credit reports and the Borrower's income and debts to assess repayment capacity. Funding depends on that review and on the Borrower's ability to repay. The Lender may decline or cancel an application before funds are released."),
    ("Late payment", "If an installment is not received within the grace period stated by the Lender, the Lender may charge a late fee allowed by applicable law. Late fee amount:$35"),
    ("Prepayment", "The Borrower may prepay all or part of the loan at any time. Prepayment terms and any refund of unearned charges follow applicable law."),
    ("Default", "The Borrower is in default if any installment is more than the stated number of days past due, if information given in the application is materially false, or if the Borrower becomes insolvent. On default the Lender may require immediate payment of the unpaid balance, subject to notice rights under applicable law."),
    ("Credit reporting", "The Lender may report the account and any default to consumer reporting agencies, which can lower the Borrower's credit score."),
    ("Collection costs", "Where permitted by law, the Borrower is responsible for reasonable collection costs and court costs on a defaulted account."),
    ("Electronic signature and records", "The Borrower agrees to sign and receive this Agreement electronically. An electronic signature has the same effect as a handwritten signature. The Borrower may request a paper copy."),
    ("Privacy and data", "The Lender uses the Borrower's personal information only to evaluate, service and collect this loan and as required by law."),
    ("Governing law", "This Agreement is governed by the laws of any applicable federal law, including the Truth in Lending Act."),
    ("Entire agreement and severability", "This is the complete agreement between the parties. If any part is found unenforceable, the rest remains in effect. Changes must be in writing and signed by both parties."),
]


INTEREST_TEXT = {
    "flat": "Interest is a flat rate calculated on the original principal for the full term. It does not reduce as installments are paid.",
    "reducing": "Interest accrues each month at the annual rate divided by twelve on the unpaid principal balance. Each installment first pays the interest accrued that month and the rest reduces principal, so the interest portion falls and the principal portion rises over the term.",
}


def terms_for(method):
    return [(t, INTEREST_TEXT[method] if body == "INTEREST_TEXT" else body) for t, body in TERMS]


class Doc(FPDF):
    def header(self):
        self.set_fill_color(*NAVY)
        self.rect(0, 0, 210, 26, "F")
        self.set_fill_color(*AMBER)
        self.rect(0, 26, 210, 1.6, "F")
        self.set_xy(12, 7)
        self.set_text_color(255, 255, 255)
        self.set_font("Helvetica", "B", 16)
        self.cell(0, 7, self.biz, new_x="LMARGIN", new_y="NEXT")
        self.set_x(12)
        self.set_font("Helvetica", "", 8.5)
        self.cell(0, 5, self.lic, new_x="LMARGIN", new_y="NEXT")
        self.set_y(32)
        self.set_text_color(20, 32, 47)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(110, 120, 135)
        self.cell(0, 6, f"{self.biz} - Loan Agreement - Page {self.page_no()}", align="C")


