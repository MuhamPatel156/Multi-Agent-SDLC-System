# ruff: noqa: E501
"""Small deterministic sample project returned by the mock Development workers."""


def files_for_role(role: str, objective: str) -> list[dict[str, str]]:
    catalog = """const products=[{id:'home',name:'Home Match Shirt',club:'North London · 2026',price:69,icon:'🔴'},{id:'away',name:'Away Match Shirt',club:'Manchester · 2026',price:64,icon:'🔵'},{id:'classic',name:'Classic Stripes',club:'Milan · Heritage',price:59,icon:'⚫'}];
const cart=new Map(),money=n=>'$'+n.toFixed(2),root=document.querySelector('#products');
root.innerHTML=products.map(p=>`<article class="product"><div class="shirt">${p.icon}</div><h3>${p.name}</h3><p>${p.club} · ${money(p.price)}</p><button data-add="${p.id}">Add to bag</button></article>`).join('');
function draw(){document.querySelector('#cart-count').textContent=[...cart.values()].reduce((a,n)=>a+n,0);document.querySelector('#cart-items').innerHTML=[...cart].map(([id,n])=>{const p=products.find(x=>x.id===id);return `<p>${p.name} × ${n} <b>${money(p.price*n)}</b></p>`}).join('')||'<p>Your bag is empty.</p>';document.querySelector('#cart-total').textContent=money([...cart].reduce((s,[id,n])=>s+products.find(p=>p.id===id).price*n,0))}
root.onclick=e=>{const id=e.target.dataset.add;if(id){cart.set(id,(cart.get(id)||0)+1);draw()}};document.querySelector('#cart-toggle').onclick=()=>document.querySelector('#cart').classList.add('open');document.querySelector('#cart-close').onclick=()=>document.querySelector('#cart').classList.remove('open');document.querySelector('#checkout').onclick=()=>{if(!cart.size)return;document.querySelector('#order-message').textContent='Demo order placed. No payment was collected.';cart.clear();draw()};draw();"""
    if role == "frontend":
        return [
            {
                "path": "index.html",
                "summary": "Football shirt shop page with a demo cart.",
                "content": """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Touchline — Football Shirts</title><link rel="stylesheet" href="styles.css"></head><body><header><a class="brand" href="#shirts">TOUCHLINE<span>.</span></a><nav>New season · Club shirts · About</nav><button id="cart-toggle">Bag <span id="cart-count">0</span></button></header><main><section class="hero"><p>THE 2026 COLLECTION</p><h1>Wear your<br><em>colours.</em></h1><p>Match day classics and everyday favourites.</p><a class="button" href="#shirts">Shop shirts ↓</a></section><section id="shirts"><h2>Fan favourites</h2><div id="products" class="products"></div></section></main><aside id="cart" class="cart"><button id="cart-close">×</button><h2>Your bag</h2><div id="cart-items"></div><p>Total <strong id="cart-total">$0.00</strong></p><button id="checkout" class="button">Place demo order</button><small>Demo only. No payment is collected.</small><p id="order-message" role="status"></p></aside><script src="app.js"></script></body></html>""",
            },
            {
                "path": "styles.css",
                "summary": "Responsive storefront styling.",
                "content": """*{box-sizing:border-box}body{margin:0;background:#f7f5f0;color:#17251e;font:16px/1.5 Arial,sans-serif}header{height:76px;padding:0 7vw;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #ddd}.brand{font-weight:900;letter-spacing:.12em;color:inherit;text-decoration:none}.brand span,h1 em{color:#ed6a43}button,.button{background:#19382a;color:white;border:0;padding:13px 20px;cursor:pointer;text-decoration:none}.hero{padding:90px 12vw;background:#dce7df}.hero h1{font-size:clamp(56px,9vw,112px);line-height:.92;margin:20px 0}.hero em{font-family:Georgia,serif}#shirts{padding:60px 7vw}.products{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:20px}.product{background:white;padding:14px}.shirt{height:200px;display:grid;place-items:center;background:#e8eee8;font-size:72px}.product button{width:100%}.cart{position:fixed;right:-420px;top:0;width:min(400px,100%);height:100vh;background:white;padding:28px;box-shadow:0 0 40px #0002;transition:right .2s}.cart.open{right:0}#cart-close{float:right}@media(max-width:600px){nav{display:none}}""",
            },
            {
                "path": "app.js",
                "summary": "Catalog, cart totals, and demo checkout interaction.",
                "content": catalog,
            },
        ]
    if role == "backend":
        return [
            {
                "path": "backend/__init__.py",
                "summary": "Backend package marker.",
                "content": "# Backend package.\n",
            },
            {
                "path": "backend/main.py",
                "summary": "FastAPI product catalog and payment-free demo order API.",
                "content": """from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Touchline Shop API")
PRODUCTS = [{"id":"home","name":"Home Match Shirt","price":69.0},{"id":"away","name":"Away Match Shirt","price":64.0},{"id":"classic","name":"Classic Stripes","price":59.0}]

class DemoOrder(BaseModel):
    product_ids: list[str] = Field(min_length=1, max_length=20)

@app.get("/api/products")
def list_products():
    return {"products": PRODUCTS}

@app.post("/api/demo-orders", status_code=201)
def create_demo_order(order: DemoOrder):
    known = {p["id"] for p in PRODUCTS}
    if any(pid not in known for pid in order.product_ids):
        raise HTTPException(status_code=422, detail="Unknown product")
    return {"status":"DEMO_ONLY","items":order.product_ids,"payment_collected":False}
""",
            },
        ]
    if role == "database":
        return [
            {
                "path": "backend/schema.sql",
                "summary": "PostgreSQL schema for catalog and demo orders.",
                "content": """CREATE TABLE products (id TEXT PRIMARY KEY, name TEXT NOT NULL, price_cents INTEGER NOT NULL CHECK (price_cents >= 0), active BOOLEAN NOT NULL DEFAULT TRUE);
CREATE TABLE demo_orders (id UUID PRIMARY KEY, status TEXT NOT NULL DEFAULT 'DEMO_ONLY', payment_collected BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE demo_order_items (order_id UUID NOT NULL REFERENCES demo_orders(id), product_id TEXT NOT NULL REFERENCES products(id), quantity INTEGER NOT NULL CHECK (quantity > 0), PRIMARY KEY (order_id, product_id));
""",
            }
        ]
    if role == "authentication":
        return [
            {
                "path": "SECURITY.md",
                "summary": "Prototype security boundaries and production gaps.",
                "content": f"# Security notes\n\nGenerated for: {objective[:400]}\n\n- Demo checkout collects and processes no payment data.\n- The sample API has no customer authentication; do not expose it publicly.\n- Keep secrets outside source control.\n- Add authorization and validate order ownership before production use.\n",
            }
        ]
    return [
        {
            "path": "README.md",
            "summary": "Local run instructions and prototype limitations.",
            "content": "# Touchline demo shop\n\nFootball shirt shop prototype with a browser cart and FastAPI demo-order API.\n\n## Start the API\n\n```powershell\npython -m venv .venv\n.venv\\Scripts\\python.exe -m pip install -r requirements.txt\n.venv\\Scripts\\python.exe -m uvicorn backend.main:app --reload\n```\n\nOpen `index.html` directly for the static shop. The page is a local prototype, checkout collects no payment, and the page is not yet wired to the API. Review generated source before use.\n",
        },
        {
            "path": "requirements.txt",
            "summary": "Runtime dependencies for the sample API.",
            "content": "fastapi>=0.115,<1\nuvicorn>=0.30,<1\n",
        },
    ]
