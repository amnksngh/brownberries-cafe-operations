import json,subprocess
from swiggy_sandbox import app
from app.kot_printing import KotPrintJob
from app.models import CashCounterEntry
from app.swiggy import SwiggyOrder
data=json.loads(subprocess.check_output(['node','tests/swiggy_parser.cjs']))
client=app.test_client()
base='http://127.0.0.1:5052'
def send(stage):
    data['stage']=stage
    r=client.post('/cafe/swiggy/import',base_url=base,json=data,headers={'Authorization':'Bearer '+app.config['SWIGGY_LOCAL_KEY']})
    print(stage,r.status_code,r.json)
    return r.status_code
assert client.get('/sandbox',base_url=base).status_code==200
assert send('delivered')==422
for stage in ('preparing','preparing','ready','picked_up','delivered','delivered'):
    assert send(stage)==200
with app.app_context():
    assert KotPrintJob.query.count()==1
    assert CashCounterEntry.query.count()==0
    assert SwiggyOrder.query.one().order.total_amount==579
for path,expected in [('/cafe/swiggy','999999999994105'),('/cafe/swiggy/999999999994105/receipt?format=thermal','13.14'),('/cafe/stats','Swiggy sales')]:
    r=client.get(path,base_url=base)
    print(path,r.status_code,expected in r.text)
    assert r.status_code==200 and expected in r.text
