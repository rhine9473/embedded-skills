import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, "../..");

const hostRoot =
  process.env.PI_TEST_HOST ||
  (process.env.APPDATA
    ? path.join(process.env.APPDATA, "npm/node_modules/@earendil-works/pi-coding-agent")
    : path.join(repoRoot, "node_modules/@earendil-works/pi-coding-agent"));

const hostRequire = createRequire(path.join(hostRoot, "package.json"));
const { createJiti } = await import(
  pathToFileURL(path.join(hostRoot, "dist/core/extensions/jiti-loader.js")).href
);
const jiti = createJiti(import.meta.url, {
  moduleCache: false,
  alias: {
    "@earendil-works/pi-coding-agent": path.join(hostRoot, "dist/index.js"),
    typebox: hostRequire.resolve("typebox"),
  },
});

const {
  default: piToolLcedaAuditExtension,
  BUNDLED_SKILL_DIR,
  MAX_GATE_RETRIES,
  classifyShellCommand,
  isLcedaPreviewImagePath,
  resolveSkillPaths,
} = await jiti.import(path.join(here, "index.ts"));

function createHarness(deps = {}) {
  const handlers = new Map();
  const tools = new Map();
  const commands = new Map();
  const pi = {
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
    },
    registerTool(def) {
      tools.set(def.name, def);
    },
    registerCommand(name, def) {
      commands.set(name, def);
    },
  };
  piToolLcedaAuditExtension(pi, deps);
  return {
    tools,
    commands,
    async emit(event, payload, ctx = {}) {
      let last;
      for (const fn of handlers.get(event) ?? []) {
        last = await fn(payload, ctx);
      }
      return last;
    },
  };
}

test("resolves bundled lceda-pcb-audit skill and inspect_lceda.py script", () => {
  const skill = resolveSkillPaths({}, BUNDLED_SKILL_DIR);
  assert.ok(skill, "bundled lceda-pcb-audit skill must exist");
  assert.ok(fs.existsSync(skill.skillFile));
  assert.ok(skill.inspectScript && fs.existsSync(skill.inspectScript));
});

test("classifyShellCommand distinguishes discovery CLI calls from project inspection", () => {
  assert.deepEqual(classifyShellCommand("lceda-pro --help"), {
    touchesLceda: false,
    isExempt: true,
    reason: "cli-discovery",
  });
  assert.deepEqual(classifyShellCommand('& "C:\\SW\\lceda-pro\\lceda-pro.exe" session list'), {
    touchesLceda: false,
    isExempt: true,
    reason: "cli-discovery",
  });
  assert.deepEqual(classifyShellCommand("lceda-pro doc api --class-name DMT_Board"), {
    touchesLceda: false,
    isExempt: true,
    reason: "cli-discovery",
  });
  assert.deepEqual(classifyShellCommand("lceda-pro doctor"), {
    touchesLceda: false,
    isExempt: true,
    reason: "cli-discovery",
  });
  assert.deepEqual(classifyShellCommand("python inspect_lceda.py --source foo.epro2"), {
    touchesLceda: false,
    isExempt: true,
    reason: "bundled-auditor",
  });

  assert.deepEqual(classifyShellCommand("git status"), {
    touchesLceda: false,
    isExempt: false,
  });

  assert.equal(
    classifyShellCommand('lceda-pro invoke --session abc --code "return 1"').touchesLceda,
    true,
  );
  assert.equal(
    classifyShellCommand("python -c \"open('board.epro2')\"").touchesLceda,
    true,
  );
  assert.equal(
    classifyShellCommand("Get-ChildItem C:\\Users\\me\\Documents\\LCEDA-Pro\\projects\\demo").touchesLceda,
    true,
  );
});

test("isLcedaPreviewImagePath flags LCEDA preview images and ignores normal screenshots", () => {
  assert.equal(
    isLcedaPreviewImagePath("C:\\Users\\me\\AppData\\Local\\Temp\\grad_v4_verify\\05682499de7c47cf.webp"),
    true,
  );
  assert.equal(
    isLcedaPreviewImagePath("C:\\temp\\IMAGE\\f7411b98b7d36bd9.webp"),
    true,
  );
  assert.equal(
    isLcedaPreviewImagePath("C:\\Users\\me\\Documents\\LCEDA-Pro\\projects\\demo\\preview.png"),
    true,
  );
  assert.equal(
    isLcedaPreviewImagePath("C:\\Users\\me\\AppData\\Local\\Temp\\orca-paste-12345.png"),
    false,
  );
  assert.equal(isLcedaPreviewImagePath("C:\\docs\\diagram.png"), false);
});

test("blocks LCEDA preview image read before lceda_inspect and enforces agent_before_settle gate", async () => {
  const inspectCalls = [];
  const harness = createHarness({
    runInspect: async (scriptPath, args) => {
      inspectCalls.push({ scriptPath, args });
      return { ok: true, output: "# Full audit ok", exitCode: 0 };
    },
  });

  await harness.emit("session_start", { reason: "startup" });
  await harness.emit("before_agent_start", {});

  // 1. Reading an LCEDA preview image before running lceda_inspect is blocked
  const blockedImg = await harness.emit("tool_call", {
    toolName: "read",
    toolCallId: "r1",
    input: { path: "C:\\temp\\grad_v4\\05682499de7c47cf.webp" },
  });
  assert.ok(blockedImg?.block, "preview image read should be blocked before lceda_inspect");
  assert.match(blockedImg.reason, /lceda_inspect/);

  // 2. Touching lceda-pro invoke without calling lceda_inspect triggers agent_before_settle gate
  await harness.emit("tool_call", {
    toolName: "powershell",
    toolCallId: "ps1",
    input: { command: 'lceda-pro invoke --session s1 --code "return 1"' },
  });

  const settle1 = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(settle1?.continue, true);
  assert.equal(settle1.entries.length, 1);
  assert.equal(settle1.entries[0].customType, "lceda-full-audit-gate");

  for (let i = 1; i < MAX_GATE_RETRIES; i++) {
    const nextSettle = await harness.emit("agent_before_settle", { entries: [] });
    assert.equal(nextSettle?.continue, true);
  }
  const capped = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(capped, undefined);

  // 3. Calling lceda_inspect with --list alone does NOT satisfy the full audit gate
  await harness.emit("before_agent_start", {});
  await harness.emit("tool_call", {
    toolName: "powershell",
    toolCallId: "ps2",
    input: { command: "python parse.py demo.epro2" },
  });
  const tool = harness.tools.get("lceda_inspect");
  assert.ok(tool);
  const listRes = await tool.execute("t-list", { list: true }, undefined, undefined, { cwd: repoRoot });
  assert.notEqual(listRes.isError, true);
  const stillBlocked = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(stillBlocked?.continue, true);

  // 3b. Calling lceda_inspect with --filter alone also does NOT satisfy the full audit gate
  const filteredRes = await tool.execute(
    "t-filter",
    { source: "demo.epro2", board: "V4", filter: "U1,VBUS" },
    undefined,
    undefined,
    { cwd: repoRoot },
  );
  assert.notEqual(filteredRes.isError, true);
  assert.deepEqual(inspectCalls[1].args, ["--source", "demo.epro2", "--board", "V4", "--filter", "U1,VBUS"]);
  const stillBlockedAfterFilter = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(stillBlockedAfterFilter?.continue, true);

  // 4. Calling lceda_inspect with a real unfiltered source clears both preview-image block and settle gate
  const auditRes = await tool.execute(
    "t-audit",
    { source: "demo.epro2", board: "V4" },
    undefined,
    undefined,
    { cwd: repoRoot },
  );
  assert.notEqual(auditRes.isError, true);
  assert.deepEqual(inspectCalls[2].args, ["--source", "demo.epro2", "--board", "V4"]);

  const imgAllowed = await harness.emit("tool_call", {
    toolName: "read",
    toolCallId: "r2",
    input: { path: "C:\\temp\\grad_v4\\05682499de7c47cf.webp" },
  });
  assert.equal(imgAllowed, undefined);

  const settlePass = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(settlePass, undefined);
});

test("/lceda-audit command toggles gate off and on", async () => {
  const harness = createHarness();
  const notices = [];
  const ctx = {
    ui: {
      notify(msg, level) {
        notices.push({ msg, level });
      },
    },
  };
  const cmd = harness.commands.get("lceda-audit");
  assert.ok(cmd);

  await cmd.handler("off", ctx);
  await harness.emit("before_agent_start", {});
  await harness.emit("tool_call", {
    toolName: "powershell",
    toolCallId: "ps-off",
    input: { command: "python read.py foo.epro2" },
  });
  assert.equal(await harness.emit("agent_before_settle", { entries: [] }), undefined);

  await cmd.handler("on", ctx);
  await harness.emit("tool_call", {
    toolName: "powershell",
    toolCallId: "ps-on",
    input: { command: "python read.py foo.epro2" },
  });
  const res = await harness.emit("agent_before_settle", { entries: [] });
  assert.equal(res?.continue, true);
  assert.equal(notices.length, 2);
});

test("inspect_lceda.py accurately replays deletions, resolves SCH value overrides, builds pin-by-pin netlist, and catches geometry defects", (t) => {
  const skill = resolveSkillPaths({}, BUNDLED_SKILL_DIR);
  assert.ok(skill?.inspectScript);

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "pi-lceda-fixture-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));

  const epruLines = [
    '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym-ic"}',
    '{"type":"ATTR","ticket":2,"id":"a1"}||{"parentId":"p1","key":"Pin Number","value":"1"}|',
    '{"type":"ATTR","ticket":3,"id":"a2"}||{"parentId":"p1","key":"Pin Name","value":"VIN"}|',
    '{"type":"ATTR","ticket":4,"id":"a3"}||{"parentId":"p2","key":"Pin Number","value":"2"}|',
    '{"type":"ATTR","ticket":5,"id":"a4"}||{"parentId":"p2","key":"Pin Name","value":"GND"}|',
    '{"type":"ATTR","ticket":6,"id":"a5"}||{"parentId":"p3","key":"Pin Number","value":"3"}|',
    '{"type":"ATTR","ticket":7,"id":"a6"}||{"parentId":"p3","key":"Pin Name","value":"CE#"}|',
    '{"type":"DOCHEAD","ticket":10}||{"docType":"DEVICE","uuid":"dev-res"}',
    '{"type":"META","ticket":11,"id":"META"}||{"title":"Res_0603","attributes":{"Value":"10K","Footprint":"fp-res"}}|',
    '{"type":"DOCHEAD","ticket":12}||{"docType":"DEVICE","uuid":"dev-ic"}',
    '{"type":"META","ticket":13,"id":"META"}||{"title":"LM66100","attributes":{"Symbol":"sym-ic","Footprint":"fp-ic","Manufacturer Part":"LM66100DCKR","Supplier Part":"C2869734"}}|',
    '{"type":"DOCHEAD","ticket":20}||{"docType":"FOOTPRINT","uuid":"fp-res"}',
    '{"type":"PAD","ticket":21,"id":"p1"}||{"num":"1","layerId":1,"centerX":-30,"centerY":0,"defaultPad":{"width":30,"height":30}}|',
    '{"type":"PAD","ticket":22,"id":"p2"}||{"num":"2","layerId":1,"centerX":30,"centerY":0,"defaultPad":{"width":30,"height":30}}|',
    '{"type":"DOCHEAD","ticket":30}||{"docType":"FOOTPRINT","uuid":"fp-ic"}',
    '{"type":"PAD","ticket":31,"id":"p1"}||{"num":"1","layerId":1,"centerX":-40,"centerY":0,"defaultPad":{"width":20,"height":20}}|',
    '{"type":"PAD","ticket":32,"id":"p2"}||{"num":"2","layerId":1,"centerX":0,"centerY":0,"defaultPad":{"width":20,"height":20}}|',
    '{"type":"PAD","ticket":33,"id":"p3"}||{"num":"3","layerId":1,"centerX":40,"centerY":0,"defaultPad":{"width":20,"height":20}}|',
    ...Array.from({ length: 8 }, (_, i) =>
      `{"type":"VIA","ticket":${40 + i},"id":"v${i}"}||{"centerX":${-35 + i * 2},"centerY":0,"viaDiameter":16}|`,
    ),
    '{"type":"DOCHEAD","ticket":50}||{"docType":"BOARD","uuid":"brd-1"}',
    '{"type":"META","ticket":51,"id":"META"}||{"title":"TestBoardV1"}|',
    '{"type":"DOCHEAD","ticket":52}||{"docType":"SCH","uuid":"sch-1"}',
    '{"type":"META","ticket":53,"id":"META"}||{"title":"SchV1","board":"brd-1"}|',
    '{"type":"DOCHEAD","ticket":54}||{"docType":"SCH_PAGE","uuid":"sp-1"}',
    '{"type":"META","ticket":55,"id":"META"}||{"title":"P1","parent":"sch-1"}|',
    '{"type":"COMPONENT","ticket":56,"id":"sc1"}||{"componentType":"NORMAL"}|',
    '{"type":"ATTR","ticket":57,"id":"sa1"}||{"parentId":"sc1","key":"Designator","value":"R1"}|',
    '{"type":"ATTR","ticket":58,"id":"sa2"}||{"parentId":"sc1","key":"Value","value":"100K"}|',
    '{"type":"ATTR","ticket":59,"id":"sa3"}||{"parentId":"sc1","key":"Device","value":"dev-res"}|',
    '{"type":"COMPONENT","ticket":60,"id":"sc2"}||{"componentType":"NORMAL"}|',
    '{"type":"ATTR","ticket":61,"id":"sa4"}||{"parentId":"sc2","key":"Designator","value":"R2"}|',
    '{"type":"ATTR","ticket":62,"id":"sa5"}||{"parentId":"sc2","key":"Device","value":"dev-res"}|',
    '{"type":"COMPONENT","ticket":63,"id":"sc3"}||{"componentType":"NORMAL"}|',
    '{"type":"ATTR","ticket":64,"id":"sa6"}||{"parentId":"sc3","key":"Designator","value":"U1"}|',
    '{"type":"ATTR","ticket":65,"id":"sa7"}||{"parentId":"sc3","key":"Device","value":"dev-ic"}|',
    '{"type":"DOCHEAD","ticket":70}||{"docType":"PCB","uuid":"pcb-1"}',
    '{"type":"META","ticket":71,"id":"META"}||{"title":"PcbV1","board":"brd-1"}|',
    '{"type":"LAYER","ticket":72,"id":"[\\"LAYER\\",1]"}||{"layerId":1,"layerType":"TOP","layerName":"Top Layer","use":true}|',
    '{"type":"LAYER","ticket":73,"id":"[\\"LAYER\\",2]"}||{"layerId":2,"layerType":"BOTTOM","layerName":"Bottom Layer","use":true}|',
    '{"type":"POLY","ticket":74,"id":"bo1"}||{"layerId":11,"polyType":"BOARD_OUTLINE","path":[0,0,"L",393.7,0,393.7,393.7,0,393.7,0,0]}|',
    '{"type":"NET","ticket":75,"id":"[\\"NET\\",\\"5V\\"]"}||{}|',
    '{"type":"NET","ticket":76,"id":"[\\"NET\\",\\"GND\\"]"}||{}|',
    '{"type":"NET","ticket":77,"id":"[\\"NET\\",\\"VOUT\\"]"}||{}|',
    '{"type":"COMPONENT","ticket":80,"id":"c1"}||{"layerId":1,"x":150,"y":150,"angle":0}|',
    '{"type":"ATTR","ticket":81,"id":"pa1"}||{"parentId":"c1","key":"Designator","value":"R1"}|',
    '{"type":"ATTR","ticket":82,"id":"pa2"}||{"parentId":"c1","key":"Device","value":"dev-res"}|',
    '{"type":"ATTR","ticket":83,"id":"pa3"}||{"parentId":"c1","key":"Footprint","value":"fp-res"}|',
    '{"type":"PAD_NET","ticket":84,"id":"[\\"PAD_NET\\",\\"c1\\",\\"1\\"]"}||{"padNet":"5V"}|',
    '{"type":"PAD_NET","ticket":85,"id":"[\\"PAD_NET\\",\\"c1\\",\\"2\\"]"}||{"padNet":"GND"}|',
    '{"type":"COMPONENT","ticket":86,"id":"c2"}||{"layerId":1,"x":380,"y":150,"angle":0}|',
    '{"type":"ATTR","ticket":87,"id":"pa4"}||{"parentId":"c2","key":"Designator","value":"R2"}|',
    '{"type":"ATTR","ticket":88,"id":"pa5"}||{"parentId":"c2","key":"Device","value":"dev-res"}|',
    '{"type":"ATTR","ticket":89,"id":"pa6"}||{"parentId":"c2","key":"Footprint","value":"fp-res"}|',
    '{"type":"PAD_NET","ticket":90,"id":"[\\"PAD_NET\\",\\"c2\\",\\"1\\"]"}||{"padNet":"VOUT"}|',
    '{"type":"PAD_NET","ticket":91,"id":"[\\"PAD_NET\\",\\"c2\\",\\"2\\"]"}||{"padNet":"GND"}|',
    '{"type":"COMPONENT","ticket":92,"id":"c3"}||{"layerId":1,"x":200,"y":260,"angle":0}|',
    '{"type":"ATTR","ticket":93,"id":"pa7"}||{"parentId":"c3","key":"Designator","value":"U1"}|',
    '{"type":"ATTR","ticket":94,"id":"pa8"}||{"parentId":"c3","key":"Device","value":"dev-ic"}|',
    '{"type":"ATTR","ticket":95,"id":"pa9"}||{"parentId":"c3","key":"Footprint","value":"fp-ic"}|',
    '{"type":"PAD_NET","ticket":96,"id":"[\\"PAD_NET\\",\\"c3\\",\\"1\\"]"}||{"padNet":"5V"}|',
    '{"type":"PAD_NET","ticket":97,"id":"[\\"PAD_NET\\",\\"c3\\",\\"2\\"]"}||{"padNet":"GND"}|',
    '{"type":"PAD_NET","ticket":98,"id":"[\\"PAD_NET\\",\\"c3\\",\\"3\\"]"}||{"padNet":"VOUT"}|',
    '{"type":"COMPONENT","ticket":99,"id":"c99"}||{"layerId":1,"x":100,"y":100,"angle":0}|',
    '{"type":"ATTR","ticket":100,"id":"pa99"}||{"parentId":"c99","key":"Designator","value":"R99"}|',
    '{"type":"COMPONENT","ticket":101,"id":"c99"}|||',
  ];

  const epruFile = path.join(tmp, "fixture.epru");
  const jsonOut = path.join(tmp, "report.json");
  fs.writeFileSync(epruFile, epruLines.join("\n"), "utf8");

  const pyCmd = process.platform === "win32" ? "python" : "python3";
  const stdout = execFileSync(
    pyCmd,
    [skill.inspectScript, "--source", epruFile, "--json-out", jsonOut],
    { encoding: "utf8" },
  );

  const report = JSON.parse(fs.readFileSync(jsonOut, "utf8"));
  assert.equal(report.audited.length, 1);
  const board = report.audited[0];

  assert.deepEqual(
    board.components.map((c) => c.des),
    ["R1", "R2", "U1"],
  );

  const r1 = board.components.find((c) => c.des === "R1");
  const r2 = board.components.find((c) => c.des === "R2");
  const u1 = board.components.find((c) => c.des === "U1");
  assert.equal(r1.value, "100K");
  assert.deepEqual(r1.flags, []);
  assert.equal(r2.value, "10K");
  assert.ok(r2.flags.includes("INHERITED_DEFAULT"));

  assert.deepEqual(u1.pins, {
    "1(VIN)": "5V",
    "2(GND)": "GND",
    "3(CE#)": "VOUT",
  });

  assert.equal(board.warnings.out_of_outline_pads.length, 1);
  assert.equal(board.warnings.out_of_outline_pads[0].des, "R2");
  assert.equal(board.warnings.out_of_outline_pads[0].pin, "2");
  assert.equal(board.warnings.via_in_pad.length, 1);
  assert.equal(board.warnings.via_in_pad[0].des, "U1");
  assert.equal(board.warnings.via_in_pad[0].via_count, 8);

  assert.match(stdout, /1\(VIN\)=5V, 2\(GND\)=GND, 3\(CE#\)=VOUT/);

  // Verify --filter narrows printed component list while preserving full report & warnings
  const reportOut = path.join(tmp, "full_report.md");
  const filteredOut = execFileSync(
    pyCmd,
    [skill.inspectScript, "--source", epruFile, "--filter", "U1", "--report-out", reportOut],
    { encoding: "utf8" },
  );
  assert.match(filteredOut, /命中 1 \/ 3 个器件/);
  assert.match(filteredOut, /\*\*U1\*\*/);
  assert.doesNotMatch(filteredOut, /- \*\*R1\*\*/);
  assert.match(filteredOut, /焊盘超出板框：`1` 处/);
  assert.ok(fs.existsSync(reportOut));
  const fullSaved = fs.readFileSync(reportOut, "utf8");
  assert.match(fullSaved, /- \*\*R1\*\*/);
  assert.match(fullSaved, /- \*\*R2\*\*/);
  assert.match(fullSaved, /- \*\*U1\*\*/);
});
