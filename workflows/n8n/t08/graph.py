"""Build n8n exports using Code for data and credentialed HTTP nodes for I/O."""

import json
from collections import defaultdict
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parent.parent
API = "http://api:8000/internal/v1/executions"
AGENT_API = "http://agents:8010/internal/v1/agent-runs"
IDENTITY = "const { projectId, taskId, executionId, schemaVersion } = $('Dispatch').first().json.body;"
EXECUTION = "{ projectId, taskId, executionId, schemaVersion }"
DEADLINE = "$('Dispatch').first().json.body.deadlineAt"
PLATFORM_URL = f"{API}/{{{{ $('Dispatch').first().json.body.executionId }}}}"
CREDENTIALS = {
    "dispatch": {"id": "t08DispatchHeader", "name": "T08 webhook dispatch"},
    "platform": {"id": "t08PlatformHeader", "name": "T08 platform workflow"},
    "media": {"id": "t08MediaHeader", "name": "T08 media tool"},
    "agent": {"id": "t08AgentHeader", "name": "T08 Agent run"},
}


def expression(source):
    return "={{ " + source + " }}"


def first(name):
    return f"$({json.dumps(name)}).first().json"


def item(value):
    return f"return [{{ json: {value} }}];"


def failed(code, message):
    envelope = f"{{ ...{EXECUTION}, outcome: 'failed', errorCode: {json.dumps(code)}, message: {json.dumps(message)} }}"
    return IDENTITY + "\n" + item(envelope)


class Graph:
    def __init__(self, workflow, title):
        self.workflow = workflow
        self.title = title
        self.nodes = []
        self.connections = defaultdict(list)
        self.node_id = lambda key: str(uuid5(NAMESPACE_URL, f"ShortDramaStudio/t08/{workflow}/{key}"))

    def node(self, name, kind, version, parameters, pos, credential=None, **options):
        node = {
            "parameters": parameters, "id": self.node_id(name), "name": name,
            "type": f"n8n-nodes-base.{kind}", "typeVersion": version, "position": list(pos),
            **options,
        }
        if credential:
            node["credentials"] = {"httpHeaderAuth": CREDENTIALS[credential]}
        self.nodes.append(node)
        return name

    def connect(self, source, target, branch=0):
        outputs = self.connections[source]
        while len(outputs) <= branch:
            outputs.append([])
        outputs[branch].append({"node": target, "type": "main", "index": 0})

    def chain(self, *nodes):
        for source, target in zip(nodes, nodes[1:]):
            self.connect(source, target)

    def code(self, name, source, pos):
        return self.node(name, "code", 2, {"jsCode": source}, pos)

    def check(self, name, condition, pos):
        return self.node(name, "if", 2.2, {"conditions": {
            "options": {"caseSensitive": True, "typeValidation": "strict", "version": 2},
            "conditions": [{
                "id": self.node_id(f"{name}/condition"), "leftValue": expression(condition),
                "rightValue": "", "operator": {"type": "boolean", "operation": "true", "singleValue": True},
            }],
            "combinator": "and",
        }, "options": {}}, pos)

    def http(self, name, credential, method, url, pos, *, body=None, query=None, retry=True, continue_on_error=False,
             timeout=3000, idempotency=None):
        parameters = {
            "method": method, "url": url, "options": {
                "timeout": timeout,
                "redirect": {"redirect": {"followRedirects": False}},
            },
        }
        if credential:
            parameters.update(authentication="genericCredentialType", genericAuthType="httpHeaderAuth")
        if body:
            parameters.update(sendBody=True, specifyBody="json", jsonBody=expression(body))
        if idempotency:
            parameters.update(sendHeaders=True, headerParameters={"parameters": [
                {"name": "Idempotency-Key", "value": expression(idempotency)},
            ]})
        if query:
            parameters.update(sendQuery=True, queryParameters={"parameters": [
                {"name": key, "value": expression(f"{query}.{key}")}
                for key in ("projectId", "taskId", "schemaVersion")
            ]})
        options = {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 1000} if retry else {}
        if continue_on_error:
            options['onError'] = 'continueRegularOutput'
        return self.node(name, "httpRequest", 4.2, parameters, pos, credential, **options)

    def dispatch(self, agent_ids=None):
        dispatch = self.node("Dispatch", "webhook", 2, {
            "httpMethod": "POST", "path": f"t08-{self.workflow.replace('_', '-')}",
            "authentication": "headerAuth", "responseMode": "responseNode", "options": {},
        }, (0, 0), "dispatch", webhookId=self.node_id("webhook"))
        accept = self.http("Accept", "platform", "POST", f"={PLATFORM_URL}/accept", (220, 0),
                           body=f"(({EXECUTION}) => ({EXECUTION}))($json.body)", retry=False)
        ack = self.node("Acknowledge", "respondToWebhook", 1.4, {
            "respondWith": "json", "responseBody": expression("{ status: $json.status }"), "options": {},
        }, (440, 0))
        # Keep the Agent IDs in one editable node. Credentials stay in Header Auth.
        ids = self.code("Agent configuration", "\n".join([
            "if ($('Accept').first().json.status !== 'accepted') return [];",
            f"return [{{ json: {json.dumps(agent_ids or {}, indent=2)} }}];",
        ]), (660, 0))
        self.result = self.http("Submit result", "platform", "POST", f"={PLATFORM_URL}/result",
                                (1980, 940), body="$json")
        self.chain(dispatch, accept, ack, ids)
        return ids

    def status(self, name, pos):
        scope = "$('Dispatch').first().json.body"
        return self.http(name, "platform", "GET", f"={PLATFORM_URL}/status", pos, query=scope)

    def agent(self, previous, *, name, role, version, key, agent, prompt, x, y,
              preserve="[]", refs="[]", branch=0):
        status = self.status(f"{name} · platform status", (x, y))
        # Use the original timestamp for Agent admission, including sub-millisecond precision.
        deadline_check = f"Date.now() < Date.parse({DEADLINE})"
        session_suffix = json.dumps('/' + agent)
        prepare = self.code(f"{name} · prepare", "\n".join([
            f"if ($input.first().json.active !== true || !({deadline_check})) return [];",
            IDENTITY,
            f"const agentId = {first('Agent configuration')}[{json.dumps(agent)}];",
            "if (!/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(agentId)) {",
            f"  throw new Error({json.dumps(f'Configure an Agent ID for {agent}.')});",
            "}",
            f"const prompt = {prompt};",
            f"const sessionName = executionId + {session_suffix};",
            item(f"{{ ...{EXECUTION}, deadlineAt: {DEADLINE}, agentId, sessionName, prompt, "
                 f"stepKey: {json.dumps(key)}, role: {json.dumps(role)}, stepVersion: {json.dumps(version)}, "
                 f"preserveTurns: {preserve}, inputRefs: {refs} }}"),
        ]), (x + 220, y))
        submit = self.http(f"{name} · submit", "agent", "POST", AGENT_API, (x + 440, y), body="$json")
        poll = self.http(f"{name} · poll", "agent", "GET", f"={AGENT_API}/{{{{ {first(submit)}.id }}}}",
                         (x + 660, y), query=first(prepare), continue_on_error=True)
        pending = self.check(f"{name} · pending", "!['succeeded', 'failed', 'expired'].includes($json.status)",
                             (x + 880, y))
        pause = self.node(f"{name} · wait", "wait", 1.1,
                          {"resume": "timeInterval", "amount": 2, "unit": "seconds"}, (x + 880, y - 210))
        before_deadline = self.code(f"{name} · before deadline",
                                    f"return {deadline_check} ? $input.all() : [];", (x + 660, y - 210))
        succeeded = self.check(f"{name} · succeeded",
                               f"$json.status === 'succeeded' && $json.result?.schemaVersion === {json.dumps(version)}",
                               (x + 1100, y))
        outcome = self.code(f"{name} · failed", "\n".join([
            "if (!['failed', 'succeeded'].includes($input.first().json.status)) return [];",
            failed("agent_step_failed", f"{name} did not yield the expected Agent output."),
        ]), (x + 1100, y + 180))
        self.connect(previous, status, branch)
        self.chain(status, prepare, submit, poll, pending, pause, before_deadline, poll)
        self.connect(pending, succeeded, 1)
        self.connect(succeeded, outcome, 1)
        self.connect(outcome, self.result)
        output = self.code(f"{name} · output", "return $input.all();", (x + 1320, y))
        self.connect(succeeded, output)
        return output

    def complete(self, previous, name, data, pos, branch=0):
        assemble = self.code(name, IDENTITY + "\n" + item(
            f"{{ ...{EXECUTION}, outcome: 'completed', data: {data}, outputs: [] }}"
        ), pos)
        self.connect(previous, assemble, branch)
        self.connect(assemble, self.result)

    def export(self):
        return {
            "id": "t08" + "".join(word.capitalize() for word in self.workflow.split("_")),
            "name": self.title, "nodes": self.nodes, "connections": {
                node: {"main": outputs} for node, outputs in self.connections.items()
            }, "settings": {"executionOrder": "v1", "saveExecutionProgress": True},
        }
