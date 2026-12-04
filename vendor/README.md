# vendor/

Operator-provided artifacts that are installed into the dev image instead of public releases.

- `vendor/mcp/<name>.tgz` — an `npm pack` tarball of the operator's own build of the
  minecraft-dev MCP, e.g. one that includes game-test tools. Point
  `config/mcp.json → servers.minecraft-dev.tarball` at it, then list its game-test tool
  names in `game_test_tools` and rebuild the dev image (`scripts/build_images.sh`).
  The build fails if the file is missing. The tools that were actually installed are
  recorded in the image seed (`/opt/modstudio/seed/mcp-tools.json`) and shown on the
  admin health page.
- `vendor/mcp/minecraft-mod/bridge-v0.4.20-modstudio.1.patch` — downstream fix for the in-game
  bridge mod of the game-test MCP (`minecraft-mod-mcp` v0.4.20, `packages/common`): real
  screenshots instead of all-black images, a working `execute_command`, and the actual game
  mode in `get_player_info`. (The MCP server itself has a separate patch, below.) During the image build
  `scripts/patch_mcp_bridge.py` downloads the three upstream source files at the pinned commit,
  applies the patch, compiles only those classes against each pinned release jar and replaces
  them there; every input and the resulting jars are pinned by SHA-256 in
  `config/mcp.json → servers.minecraft-mod.game_mod_jars / game_mod_patch`.
  To change the patch: edit it, update `patch_sha256`, then inside the dev image run
  `python scripts/patch_mcp_bridge.py --upstream-dir /opt/modstudio/mcp-game-mods/minecraft-mod --out-dir /tmp/out --print-sha256`
  (with the *upstream* jars in `--upstream-dir`) and pin the printed hashes.
  To go back to the plain release, delete `game_mod_patch`: the `upstream` jars are then installed as released.
  Since 2026-11-04 it also covers the Forge 1.7.10 bridge (`1.7.10-forge`, compiled with `--release 8`).
- `vendor/mcp/minecraft-mod/server-v0.4.20-modstudio.1.json` — downstream fix for the MCP **server**
  (`minecraft-mod-mcp@0.4.20` npm package), referenced by `config/mcp.json → servers.minecraft-mod.server_patch`
  and applied by `docker/install-npm-tools.mjs` right after `npm ci`. It is a list of exact find/replace edits on
  the bundled `dist/` files: each file's SHA-256 is pinned and each edit must match exactly `count` times, or the
  image build fails. It fixes two bugs that turned one transient download error during a first-time Forge
  install into a permanently broken install (found with Forge 1.7.10, VERIFICATION.md §16):
  the curl fallback crashed with `Dynamic require of "fs" is not supported`, and the installer wrote the version
  JSON before downloading the libraries, so later launches skipped the install and died with
  `Could not find or load main class net.minecraft.launchwrapper.Launch`. To drop it, remove `server_patch`.
