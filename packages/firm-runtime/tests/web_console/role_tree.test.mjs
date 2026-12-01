import assert from "node:assert/strict";
import test from "node:test";
import {buildRoleForest} from "../../src/firm_runtime/web_console/role_tree.js";

const addresses = (nodes) => nodes.map((node) => node.role.address);

test("role hierarchy is ordered independently of arrival order without changing input", () => {
  const roles = ["founder/z", "founder/a/child", "founder", "founder/a"]
    .map((address) => Object.freeze({address}));
  Object.freeze(roles);
  const forest = buildRoleForest(roles);
  assert.equal(forest.length, 1);
  assert.equal(forest[0].role.address, "founder");
  assert.deepEqual(addresses(forest[0].children), ["founder/a", "founder/z"]);
  assert.equal(forest[0].children[0].children[0].role.address, "founder/a/child");
  assert.deepEqual(buildRoleForest([...roles].reverse()), forest);
});

test("partially loaded branches stay visible when their parent is absent", () => {
  const role = {address: "founder/team/worker"};
  assert.deepEqual(buildRoleForest([role]), [{role, children: []}]);
  assert.deepEqual(buildRoleForest([]), []);
});

test("a branch whose middle manager is not loaded becomes its own sorted root", () => {
  const forest = buildRoleForest([
    {address: "founder/b/worker"}, {address: "founder"}, {address: "founder/a"}, {address: "founder/b/worker/intern"},
  ]);
  assert.deepEqual(addresses(forest), ["founder", "founder/b/worker"]);
  assert.deepEqual(addresses(forest[0].children), ["founder/a"]);
  assert.deepEqual(addresses(forest[1].children), ["founder/b/worker/intern"]);
});

test("each role keeps its own record object, so callers can match nodes back to roles", () => {
  const founder = {address: "founder", employee_id: "e1"};
  const report = {address: "founder/a", employee_id: "e2"};
  const [root] = buildRoleForest([report, founder]);
  assert.equal(root.role, founder);
  assert.equal(root.children[0].role, report);
});
