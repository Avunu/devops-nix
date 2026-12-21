// Writes beside the specs, as a sign-in step saves its session.
import {mkdirSync, writeFileSync} from "node:fs";
import {test as setup} from "@playwright/test";

setup("saves a state beside the specs", async () => {
  mkdirSync(new URL("../.auth/", import.meta.url), {recursive: true});
  writeFileSync(new URL("../.auth/state.json", import.meta.url), "{}");
});
