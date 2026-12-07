"""Scoped read-only notification UI contracts; no network or model execution."""
import json
import re
import shutil
import subprocess

from flask import Flask, render_template
import pytest

from tests.test_watch_portal import DOM_HARNESS, ROOT, REVIEW, fixtures
from tests.test_watch_scope_portal import PUMP, COMPRESSOR, scope_catalog, scope_bootstrap


def page(watch_id=PUMP, enabled=True, capability=True):
    catalog = scope_catalog()
    for item in catalog["scopes"]:
        item["capabilities"]["notifications_read"] = capability
    app = Flask("notification-portal", template_folder=str(REVIEW / "templates"))
    app.config.update(WATCH_NOTIFICATIONS_UI_ENABLED=enabled)
    with app.test_request_context():
        return render_template("watch.html", nonce="notification-test",
                               watch_scope_catalog=catalog, selected_watch_id=watch_id)


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
@pytest.mark.parametrize("enabled,capability", [(False, True), (True, False), (True, True)])
def test_visibility_requires_independent_ui_flag_and_scope_capability(watch_id, enabled, capability):
    html = page(watch_id, enabled, capability)
    shown = enabled and capability
    assert ('src="/static/watch-notifications.js"' in html) == shown
    assert ('id="notifications"' in html) == shown
    assert scope_bootstrap(html)["capabilities"]["notifications_read"] == shown
    if shown:
        assert "HTTP acceptance does not prove a visible Teams message" in html
        assert "cannot send, retry, reconcile, acknowledge or close anything" in html
        section = html.split('<section id="notifications"', 1)[1].split("</section>", 1)[0]
        assert re.findall(r'<button[^>]*>([^<]+)</button>', section) == [
            "Refresh delivery receipts", "Dismiss delivery detail"]


def run_dom(behavior, *, watch_id=PUMP, enabled=True):
    html = page(watch_id, enabled)
    harness = DOM_HARNESS.split('for (const file of ["watch.js",')[0]
    script = ("const F=" + json.dumps(fixtures()) + ";\nconst IDS="
              + json.dumps(re.findall(r'\bid="([^"]+)"', html))
              + ";\nconst BOOT=" + json.dumps(scope_bootstrap(html)) + ";\n" + harness + r"""
nodes["watch-scope-bootstrap"].textContent=JSON.stringify(BOOT);
location.search=BOOT.selected_watch_id==="midstream-observations-v1"?"":"?watch_id="+BOOT.selected_watch_id;
location.assign=()=>{};
const id="a".repeat(64), next="b".repeat(64);
const safe={watch_id:BOOT.selected_watch_id,IsSynthetic:true,OperationalUse:"prohibited",execution_allowed:false};
const row={delivery_id:id,case_id:"c".repeat(64),material_revision_id:"d".repeat(64),
 destination_id:"e".repeat(64),card_sha256:"f".repeat(64),watch_id:BOOT.selected_watch_id,
 human_state_managed_separately:true,delivery:{status:"accepted",http_accepted:true,posted:false}};
let corrupt=null, offline=false, delayed=null;
const pages={
 status:{...safe,status:"disabled",admission_enabled:false,sender_enabled:false,
   destination_available:false,external_delivery_accepted:false,human_actions_enabled:false},
 outbox:{...safe,outbox:[],next:null,truncated:false},
 read_delivery:{...safe,delivery:row,receipts:[],next:null,truncated:false}
};
intercept=(path,options)=>{
 if(!path.startsWith("/api/watch/notifications")) return null;
 if(delayed) return delayed(path,options);
 if(offline) return Promise.resolve({ok:false,status:503});
 const op=new URL(path,location.origin).pathname.split("/").at(-1);
 const data=structuredClone(pages[op==="notifications"?"status":op]);
 if(corrupt) corrupt(data,op);
 return Promise.resolve({ok:true,json:async()=>({...safe,
   notification_service_version:"watch-notification-views-v1",data})});
};
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch.js","utf8"));
vm.runInThisContext(fs.readFileSync("agentic_itops/review/static/watch-notifications.js","utf8"));
(async()=>{await flush();
""" + behavior + r"""
console.log("Notification DOM passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
""")
    node = shutil.which("node")
    assert node
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True,
                            cwd=ROOT, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("watch_id", [PUMP, COMPRESSOR])
def test_reads_are_scoped_disabled_is_not_empty_backlog_claim_and_refresh_is_manual(watch_id):
    run_dom(r"""
assert.match(nodes["notifications-summary"].textContent,/Disabled/);
assert.match(nodes["notifications-outbox"].textContent,/does not prove there is no retained backlog/);
assert.match(nodes["notifications-request-status"].textContent,/Reads do not authorize/);
const reads=requests.filter(item=>item.path.startsWith("/api/watch/notifications"));
assert.equal(reads.length,2);
for(const item of reads) {
 const url=new URL(item.path,location.origin);
 assert.equal(url.searchParams.get("watch_id"),BOOT.selected_watch_id==="midstream-observations-v1"?null:BOOT.selected_watch_id);
 assert.ok(!item.options.method || item.options.method==="GET");
}
await flush();
assert.equal(requests.filter(item=>item.path.startsWith("/api/watch/notifications")).length,2);
""", watch_id=watch_id)


def test_disabled_ui_does_not_fetch_and_transport_rejects_capability_bypass():
    run_dom(r"""
assert.equal(requests.filter(item=>item.path.startsWith("/api/watch/notifications")).length,0);
await assert.rejects(WatchPortal.read("/api/watch/notifications",new AbortController().signal),/not available/);
""", enabled=False)


@pytest.mark.parametrize("corruption", [
    'data.watch_id="foreign"',
    "data.execution_allowed=true",
    'if(op==="outbox") data.next="not-a-cursor"',
    'if(op==="outbox") {data.next=next;data.truncated=true;}',
    'if(op==="outbox") data.outbox=[{delivery_id:id},{delivery_id:id}]',
    'if(op==="outbox") data.outbox=[{...row,watch_id:"foreign"}]',
    'if(op==="outbox") data.outbox=[{...row,delivery:{status:"accepted",http_accepted:true,posted:true}}]',
])
def test_malformed_scope_safety_or_pagination_is_explicit_failure(corruption):
    run_dom("corrupt=(data,op)=>{" + corruption + r"""};
nodes["notifications-refresh"].dispatchEvent(new Event("click")); await flush();
assert.match(nodes["notifications-request-status"].textContent,/Notification reads unavailable/);
assert.match(nodes["notifications-request-status"].textContent,/No delivery/);
""")


def test_bounded_outbox_and_receipt_reads_never_turn_accepted_into_posted():
    run_dom(r"""
pages.outbox.outbox=[row];
pages.outbox.next=id;pages.outbox.truncated=true;
nodes["notifications-refresh"].dispatchEvent(new Event("click")); await flush();
const buttons=node=>node.children.flatMap(child=>[...(child.tagName==="BUTTON"?[child]:[]),...buttons(child)]);
const inspect=buttons(nodes["notifications-outbox"]).find(button=>button.textContent==="Inspect delivery receipts");
assert.ok(inspect);inspect.dispatchEvent(new Event("click"));await flush();
assert.equal(nodes["notifications-panel"].hidden,false);
assert.match(nodes["notifications-detail"].textContent,/acceptance alone does not confirm a posted message/);
assert.match(nodes["notifications-detail"].textContent,/Recorded delivery state: Accepted/);
assert.match(requests.at(-1).path,/delivery_id=aaaaaaaa/);
nodes["notifications-dismiss"].dispatchEvent(new Event("click"));
assert.equal(nodes["notifications-panel"].hidden,true);
const more=buttons(nodes["notifications-outbox"]).find(button=>button.textContent==="Read next outbox page");
assert.ok(more);
pages.outbox.next=null;pages.outbox.truncated=false;
more.dispatchEvent(new Event("click"));await flush();
assert.ok(requests.some(item=>item.path.includes("after="+id)));
""")


def test_failed_refresh_preserves_prior_receipts_and_never_claims_delivery():
    run_dom(r"""
const prior=nodes["notifications-outbox"].textContent;
offline=true;nodes["notifications-refresh"].dispatchEvent(new Event("click"));await flush();
assert.equal(nodes["notifications-outbox"].textContent,prior);
assert.match(nodes["notifications-request-status"].textContent,/unavailable.*503/);
assert.equal(nodes["notifications-refresh"].disabled,false);
""")


def test_script_has_no_mutations_polling_or_unsafe_html():
    script = (REVIEW / "static" / "watch-notifications.js").read_text("utf-8")
    for unsafe in ("innerHTML", "insertAdjacentHTML", "setInterval", "localStorage", "sessionStorage"):
        assert unsafe not in script
    assert not re.search(r"\bmethod\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", script)
    assert 'limit: "20"' in script
