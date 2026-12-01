// The owner console's JS suite. `node --test` on this file runs every module's tests;
// the fake DOM loads first so no module boots itself against a test's globals.
import "./web_console_fake_dom.mjs";
import "./web_console/format.test.mjs";
import "./web_console/dom.test.mjs";
import "./web_console/role_tree.test.mjs";
import "./web_console/system.test.mjs";
import "./web_console/overview.test.mjs";
import "./web_console/results.test.mjs";
import "./web_console/inbox.test.mjs";
import "./web_console/team.test.mjs";
import "./web_console/analysis.test.mjs";
import "./web_console/app.test.mjs";
