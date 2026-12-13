"""Disposable local sandbox. No production database, AWS access or physical printer."""
import secrets
import tempfile
import json
from pathlib import Path
from flask import request,session,abort,render_template_string
from app import create_app
from app.extensions import db
from app.models import User,MenuItem,MenuCategory,CafeKitchenTicket
from app.kot_printing import KotPrintStation
from waitress import serve

app=create_app(instance_path=Path(tempfile.mkdtemp(prefix='bb-swiggy-test-')),initialize_legacy_leaves=False)
app.config.update(SECRET_KEY=secrets.token_hex(32),SESSION_COOKIE_NAME='bb_swiggy_sandbox',
    SWIGGY_LOCAL_KEY=secrets.token_urlsafe(32),PUBLIC_BASE_URL='http://127.0.0.1:5052')
with app.app_context():
    admin=User(full_name='Local test',email='local@invalid.test',role='admin',password_hash='x',active=True)
    cat=MenuCategory(name='Swiggy test menu')
    db.session.add_all([admin,KotPrintStation(id=1,name='Preview only',printer='Simulated',test_mode=True,enabled=True,token_hash=secrets.token_hex(32))])
    for name in ['Burger + Cold Coffee (250 mL)','Mushroom Duplex']:
        db.session.add(MenuItem(category=cat,name=name,price=100,item_type='veg'))
    db.session.commit()
    app.config['SWIGGY_LOCAL_ACTOR']=admin.id

@app.before_request
def local_only():
    if request.host!='127.0.0.1:5052' or request.remote_addr!='127.0.0.1':
        abort(403)
    if request.method!='GET' and request.path!='/cafe/swiggy/import':
        abort(403)

@app.get('/sandbox')
def sandbox():
    session['user_id']=app.config['SWIGGY_LOCAL_ACTOR']
    return render_template_string("""<!doctype html><meta charset=utf-8><title>Swiggy test</title>
    <style>body{max-width:760px;margin:5vh auto;padding:20px;font:17px/1.6 system-ui;color:#462d1c}article{padding:16px;background:#f7f3eb;margin:12px 0}input{width:95%}</style>
    <h1>Brownberries · Swiggy test</h1><p>Isolated sample data. Printing is simulated. Restarting resets this sandbox.</p>
    <a href="/cafe/swiggy">Cashier receipts</a> · <a href="/cafe/stats">Statistics</a>
    <details><summary>Local extension pairing key</summary><input readonly value="{{ key }}" onclick="this.select()"></details>
    <h2>Kitchen tickets</h2>{% for t in tickets %}<article><b>{{ t.print_label }} · {{ t.table }}</b>
    {% for item in t.table_items %}<div>{{ item.name }} &times; {{ item.current }}</div>{% endfor %}</article>{% else %}No tickets yet.{% endfor %}""",
    key=app.config['SWIGGY_LOCAL_KEY'],tickets=[json.loads(t.contents_json) for t in CafeKitchenTicket.query.all()]),200,{'Cache-Control':'no-store','X-Frame-Options':'DENY'}

if __name__=='__main__':
    serve(app,host='127.0.0.1',port=5052)
