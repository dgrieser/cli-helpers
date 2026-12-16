// Preload for the npm launcher of Codex (bin/codex.js of @openai/codex), loaded
// with node --import by the codex function of bash_aliases.d.
//
// The launcher starts the native binary with argv[0] set to its full path under
// node_modules, which Ptyxis shows as the command name of the tab. This preload
// sets argv[0] to "codex" instead. It leaves the launcher file alone, so an
// update of Codex (also one Codex runs itself) does not undo it, and the
// launcher keeps finding the binary and setting its environment.
import childProcess from "node:child_process";
import { realpathSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const NAME = "codex";
const LAUNCHER = path.join("@openai", "codex", "bin", "codex.js");

// Keep the preload out of the node processes Codex starts: the launcher copies
// process.env into the environment of the binary after this runs.
function dropPreload() {
    const options = process.env.NODE_OPTIONS;
    if (typeof options !== "string") {
        return;
    }
    // node gives the resolved path here, the option may name a link to it
    // (make install-links)
    const self = realpathSync(fileURLToPath(import.meta.url));
    const isSelf = (option) => {
        if (!option.startsWith("--import=")) {
            return false;
        }
        let file = option.slice("--import=".length);
        try {
            if (file.startsWith("file:")) {
                file = fileURLToPath(file);
            }
            return realpathSync(file) === self;
        } catch {
            return false;
        }
    };
    const kept = options.split(/\s+/).filter((option) => option !== "" && !isSelf(option));
    if (kept.length > 0) {
        process.env.NODE_OPTIONS = kept.join(" ");
    } else {
        delete process.env.NODE_OPTIONS;
    }
}

function isCodexLauncher(script) {
    if (!script) {
        return false;
    }
    try {
        return realpathSync(script).endsWith(path.sep + LAUNCHER);
    } catch {
        return false;
    }
}

function shortenArgv0() {
    // Newer launchers replace node with the binary (process.execve)
    const execve = process.execve;
    if (typeof execve === "function") {
        process.execve = function (file, args, env) {
            if (Array.isArray(args) && args.length > 0 && args[0] === file) {
                args = [NAME, ...args.slice(1)];
            }
            return execve.call(this, file, args, env);
        };
    }
    // older ones spawn it as a child
    const spawn = childProcess.spawn;
    childProcess.spawn = function (file, args, options) {
        if (
            typeof file === "string" &&
            path.basename(file) === NAME &&
            Array.isArray(args) &&
            options !== null &&
            typeof options === "object" &&
            options.argv0 === undefined
        ) {
            options = { ...options, argv0: NAME };
        }
        return spawn.call(this, file, args, options);
    };
    // so the launcher's import { spawn } gets the wrapper
    syncBuiltinESMExports();
}

dropPreload();
if (isCodexLauncher(process.argv[1])) {
    shortenArgv0();
}
