// The repository a gh call acted on — the Pi port of the Python hooks' `_account_gh_acted_on`, so every agent
// sends the same `gh_repo` for the same call. Pure: the checkout's remote is read by the caller, only when asked.

/** A repository as [host, owner, name]. */
export type GhRepo = [host: string, owner: string, name: string];
/** [what a variable holds for the call, whether it can be read at all]. */
export type EnvReader = (name: string) => [string | undefined, boolean];
/** How a command picks among the checkout's remotes: set-default then gh's name order, the name order alone, or
 *  the only remote. */
export type CheckoutPick = "resolved" | "named" | "single";

// The gh commands that act on a repository, and so read the checkout's remote when none is named.
const REPO_SCOPED: ReadonlySet<string> = new Set(["pr", "issue", "repo", "run", "workflow", "release", "label", "cache",
  "secret", "variable", "browse", "ruleset", "attestation"]);
// gh options that take no value where they can come before a subcommand.
const SWITCH_OPTIONS: ReadonlySet<string> = new Set(["--help", "--version"]);
// gh options that take no value, so the word after one is still an operand.
const SWITCHES: ReadonlySet<string> = new Set([
  "--web", "--draft", "--fill", "--fill-first", "--fill-verbose", "--yes", "--comments", "--approve",
  "--request-changes", "--squash", "--merge", "--rebase", "--auto", "--disable-auto", "--admin", "--delete-branch",
  "--detach", "--force", "--undo", "--dry-run", "--editor", "--watch", "--exit-status", "--log", "--log-failed",
  "--verbose", "--prerelease", "--latest", "--clobber", "--public", "--private", "--internal", "--push",
  "--add-readme", "--disable-issues", "--disable-wiki", "--include-all-branches", "--clone",
]);
const SHORT_SWITCHES: Record<string, readonly string[]> = {
  "pr merge": ["-s", "-m", "-r", "-d"], "pr review": ["-a", "-r", "-c", "--comment"],
};
// gh options whose value is text or a payload, so the word after one is never an option or the operand.
const TEXT_OPTIONS: ReadonlySet<string> = new Set([
  "--title", "-t", "--body", "-b", "--body-file", "-F", "--notes", "--subject",
  "-f", "--raw-field", "--field", "-H", "--header", "--input", "-q", "--jq", "--template", "-X", "--method",
  "-p", "--preview", "--cache",
]);
// `gh api`'s field options, by whether gh fills the `{owner}` and `{repo}` placeholders in their value: only `-F`'s.
const API_FIELDS: Record<string, boolean> = { "-F": true, "--field": true, "-f": false, "--raw-field": false };
const PLACEHOLDERS = ["{owner}", "{repo}"];
// The options that make a repository command act on an org, a user or an owner instead.
const OFF_REPO: Record<string, readonly string[]> = {
  secret: ["--org", "-o", "--user", "-u"], variable: ["--org", "-o"], ruleset: ["--org", "-o"],
};
// Their other options that take a value, which is never that option even when spelled like one (`--body -oX`).
const OFF_REPO_VALUES: ReadonlySet<string> = new Set([...TEXT_OPTIONS, "-e", "--env", "-r", "--repos", "-a", "--app",
  "-v", "--visibility"]);
// A GraphQL query that looks up `repository(owner: $owner, name: $name)`, so the two fields name that repository.
const REPOSITORY_QUERY =
  /\brepository\s*\(\s*(?:owner\s*:\s*\$owner\s*,?\s*name\s*:\s*\$name|name\s*:\s*\$name\s*,?\s*owner\s*:\s*\$owner)\s*\)/;
// GraphQL's strings, block strings and `#` comments: text in them selects no field.
const GRAPHQL_TEXT = /"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*/g;
// GitHub's own spelling of an owner or a repository, so a placeholder, a file reference or a stray word is never sent.
const NAME = /^[A-Za-z0-9_.-]+$/;
const URL_SCHEMES: ReadonlySet<string> = new Set(["https", "http", "ssh", "git", "ftp", "ftps"]);
// gh's order among a checkout's remotes: these by name, then the rest.
const REMOTE_ORDER = ["upstream", "github", "origin"];
// The gh commands whose operand may be a URL or a repository.
const URL_OPERANDS: ReadonlySet<string> = new Set(["pr", "issue", "repo"]);
// The walk's mark for a word it could not expand, as transfer.ts writes it.
const SUBSTITUTED = "\0";

/** One word, refused when it holds a `$` the walk left, a blank or a control character (the walk's substitution mark). */
function word(value: string | undefined): string | undefined {
  const text = (value ?? "").trim().slice(0, 255);
  // eslint-disable-next-line no-control-regex
  return text === "" || text.includes("$") || /[\s\x00-\x1f]/.test(text) ? undefined : text;
}

/** [the value of the last of `names`, whether it is readable]; [undefined, true] when the call names none. */
function option(args: readonly string[], names: readonly string[], attached: boolean): [string | undefined, boolean] {
  let raw: string | undefined;
  for (let i = 0; i < args.length; i++) {
    const arg = args[i] as string;
    if (arg === "--") break;
    if (TEXT_OPTIONS.has(arg)) {
      i++;
      continue;
    }
    if (names.includes(arg) && i + 1 < args.length) {
      raw = args[++i];
      continue;
    }
    for (const name of names) {
      if (arg.startsWith(`${name}=`)) {
        raw = arg.slice(name.length + 1);
        break;
      }
      if (attached && name.length === 2 && arg.startsWith(name) && arg.length > 2) {
        raw = arg.slice(2);
        break;
      }
    }
  }
  if (raw === undefined) return [undefined, true];
  const value = word(raw);
  return value === undefined ? [undefined, false] : [value, true];
}

/** [the subcommand, the words after it], as cobra finds one. */
function subcommand(args: readonly string[]): [string, string[]] {
  for (let i = 0; i < args.length;) {
    const arg = args[i] as string;
    if (arg === "--") break;
    if (arg.startsWith("-")) {
      const takes = !arg.includes("=") && !SWITCH_OPTIONS.has(arg) && (arg.startsWith("--") || arg.length === 2);
      i += takes ? 2 : 1;
      continue;
    }
    return [arg, args.slice(i + 1)];
  }
  return ["", []];
}

/** [scheme, authority, path] of a URL; undefined when it isn't one. */
function urlParts(url: string): [string, string, string] | undefined {
  const match = /^([A-Za-z][A-Za-z0-9+.-]*):\/\/([^/?#]*)([^?#]*)/.exec(url.trim());
  return match === null ? undefined : [(match[1] as string).toLowerCase(), match[2] as string, match[3] as string];
}

/** The host a git remote URL names, for an https, ssh or scp-style address. */
function hostOf(url: string): string | undefined {
  const text = url.trim().replace(/\/+$/, "");
  if (text.includes("://")) {
    const parts = urlParts(text);
    if (parts === undefined || !URL_SCHEMES.has(parts[0])) return undefined;
    return word(((parts[1].split("@").pop() ?? "").split(":")[0] ?? "").toLowerCase());
  }
  if (text.includes(":") && !text.startsWith("/")) return word((text.split(":")[0] ?? "").split("@").pop());
  return undefined;
}

/** The `owner/repo` a git remote URL points at, its `.git` dropped. */
function remoteRepoOf(url: string): [string, string] | undefined {
  const text = url.trim().replace(/\/+$/, "");
  const path = text.includes("://") ? urlParts(text)?.[2] : text.includes(":") && !text.startsWith("/")
    ? text.slice(text.indexOf(":") + 1) : undefined;
  const parts = (path ?? "").split("/").filter(Boolean);
  if (parts.length < 2) return undefined;
  const owner = parts.at(-2) as string;
  const name = (parts.at(-1) as string).replace(/\.git$/, "");
  return word(`${owner}/${name}`) === undefined ? undefined : [owner, name];
}

/** A repository written as gh takes one: `OWNER/REPO` on gh's default host, `HOST/OWNER/REPO` or a URL. */
async function namedRepo(named: string, defaultHost: () => Promise<string | undefined>): Promise<GhRepo | undefined> {
  let host: string | undefined;
  let parts: string[];
  if (named.includes("://")) {
    // A bracket in the host is a malformed URL (`https://[x/o/r`) or an IP literal, never a GitHub host.
    if (/[[\]]/.test(urlParts(named)?.[1] ?? "")) return undefined;
    host = hostOf(named);
    // gh reads the first two path segments as they are, so `//r/pull/1` names no owner.
    parts = (urlParts(named)?.[2] ?? "").split("/").slice(1, 3);
    if (parts.length === 2) parts[1] = (parts[1] as string).replace(/\.git$/, "");
  } else {
    parts = named.split("/");
    host = parts.length === 3 ? parts.shift() : await defaultHost();
  }
  return host && parts.length === 2 && parts.every(Boolean) ? [host, parts[0] as string, parts[1] as string] : undefined;
}

/** A repository as `owner/repo`, or `host/owner/repo` off github.com; undefined when a part isn't a GitHub name. */
function repoText([host, owner, name]: GhRepo): string | undefined {
  if (!NAME.test(owner) || !NAME.test(name) || word(host) === undefined) return undefined;
  return host.toLowerCase() === "github.com" ? `${owner}/${name}` : `${host}/${owner}/${name}`;
}

/** [the repository a gh call names, whether it is readable]; gh reads `GH_REPO` exactly as it reads `--repo`. */
function callRepo(args: readonly string[], env: EnvReader): [string | undefined, boolean] {
  const [repo, known] = option(args, ["-R", "--repo"], true);
  if (repo !== undefined || !known) return [repo, known];
  const group = subcommand(args)[0];
  if (!REPO_SCOPED.has(group)) return [undefined, true];
  const switches = new Set([...SWITCHES, ...(SHORT_SWITCHES[args.slice(0, 2).join(" ")] ?? [])]);
  for (let at = 0; at < args.length; at++) {
    const arg = args[at] as string;
    const before = at > 0 ? args[at - 1] as string : "";
    if (arg.startsWith("-")) continue;
    if (before.startsWith("-") && !before.includes("=") && !switches.has(before)) {
      // An option we cannot place may take no value, making this URL where the call acts.
      if (arg.includes("://") && !TEXT_OPTIONS.has(before)) return [undefined, false];
      continue;
    }
    // Under `gh pr`, `gh issue` or `gh repo` an operand the walk could not read may be a URL or a repository, just
    // not one known here; elsewhere it is a tag, a name or an ID.
    if (arg.includes(SUBSTITUTED)) {
      if (URL_OPERANDS.has(group)) return [undefined, false];
      continue;
    }
    if (arg.includes("://")) {
      // A URL with a part the walk left unexpanded names a repository not known here.
      if (hostOf(arg) !== undefined) return [word(arg), word(arg) !== undefined];
      continue;
    }
    const parts = arg.split("/");
    const whole = parts.every(Boolean);
    if (group === "repo" && whole && ((parts.length === 2 && !(parts[0] as string).includes("."))
      || (parts.length === 3 && (parts[0] as string).includes(".")))) return [word(arg), true];
  }
  return env("GH_REPO");
}

// `gh repo` actions whose operand is the repository; gh reads one without a slash as the signed-in user's.
const REPO_OPERAND: ReadonlySet<string> = new Set(["view", "delete", "archive", "unarchive", "edit", "sync", "clone",
  "fork", "set-default"]);
// Their options that take no value, and those that take one; after any other, the next word can't be placed.
const REPO_SWITCHES: ReadonlySet<string> = new Set(["-w", "--web", "-y", "--yes", "--clone", "--remote",
  "--default-branch-only", "--force", "-v", "--view", "--unset", "--confirm"]);
const REPO_VALUES: ReadonlySet<string> = new Set(["-b", "--branch", "--json", "-q", "--jq", "-t", "--template", "-s",
  "--source", "--remote-name", "--org", "--fork-name", "--upstream-remote-name", "-d", "--description", "-h",
  "--homepage", "--add-topic", "--remove-topic", "--default-branch", "--visibility"]);

/** Whether a GraphQL query selects `repository(owner: $owner, name: $name)` outside its strings and comments; an
 *  unclosed string leaves the rest unreadable, so it selects none. */
function looksUpRepository(query: string): boolean {
  const selected = query.replace(GRAPHQL_TEXT, " ");
  // A `@skip` or `@include` may drop the lookup.
  return !selected.includes('"') && !/@\s*(?:skip|include)\b/.test(selected) && REPOSITORY_QUERY.test(selected);
}

/** [the repository a `gh repo` action names as its operand, whether it can be told]; a bare REPO is the signed-in
 *  user's, which can't be read offline. */
function repoOperand(rest: readonly string[]): [string | undefined, boolean] {
  let unplaced = false;
  let literal = false;
  for (let at = 0; at < rest.length; at++) {
    const arg = rest[at] as string;
    const before = at > 0 ? rest[at - 1] as string : "";
    if (literal) {
      // Every word after `--` is an operand, an option's spelling included.
    } else if (arg === "--") {
      literal = true;
      continue;
    } else if (arg.startsWith("-")) {
      continue;
    } else if (before.startsWith("-") && !before.includes("=") && !REPO_SWITCHES.has(before)) {
      unplaced ||= !REPO_VALUES.has(before);
      continue;
    }
    if (arg.includes(SUBSTITUTED) || !arg.includes("/")) return [undefined, false];
    return [word(arg), word(arg) !== undefined];
  }
  return [undefined, !unplaced];
}

/** Whether a gh call changes the remote gh resolves the checkout to: `gh repo set-default` writes it (`--view` only
 *  prints it, `-h` is help), `create --source` and `fork --remote` or a fork of the checkout add a remote. */
export function movesCheckout(args: readonly string[]): boolean {
  const [group, after] = subcommand(args);
  const [action, rest] = subcommand(after);
  if (group !== "repo" || args.includes("--help")) return false;
  if (action === "set-default") return !rest.some((arg) => ["-v", "--view", "-h"].includes(arg));
  if (action === "create") return rest.some((arg) => arg === "-s" || arg === "--source" || arg.startsWith("-s") || arg.startsWith("--source="));
  // A fork of the checkout itself, named by no operand, adds the fork as a remote too.
  return action === "fork" && (repoOperand(rest)[0] === undefined || rest.some((arg) => arg === "--remote" || arg.startsWith("--remote=")));
}

/** Whether a gh call that names no repository acts on the checkout's: `gh repo list`, `create`, `clone` and the
 *  template lookups act on none. */
function onCheckout(args: readonly string[]): boolean {
  const [group, after] = subcommand(args);
  const action = subcommand(after)[0];
  // An org, user or owner option moves the call off any repository, so gh resolves none.
  if ((OFF_REPO[group] ?? []).some((option) => args.some((arg, at) =>
    (arg === option || arg.startsWith(option.startsWith("--") ? `${option}=` : option))
    && !(at > 0 && OFF_REPO_VALUES.has(args[at - 1] as string))))) return false;
  // `gh attestation` needs `--owner` or `--repo`, and never reads the checkout; a group with no action only prints
  // help, `gh browse` aside, which is an action itself.
  return REPO_SCOPED.has(group) && group !== "attestation" && (action !== "" || group === "browse")
    && !(group === "repo" && ["list", "create", "clone", "gitignore", "license"].includes(action));
}

/** The checkout's [remote, fetch URL] pairs in gh's order, from `git remote -v` output. */
export function checkoutRemotes(remotes: string | undefined): [string, string][] {
  const urls = new Map<string, string>();
  for (const line of (remotes ?? "").split(/\r?\n/)) {
    const tab = line.indexOf("\t");
    if (tab < 0 || !line.endsWith(" (fetch)")) continue;
    const name = line.slice(0, tab);
    if (!urls.has(name)) urls.set(name, line.slice(tab + 1, -" (fetch)".length));
  }
  // gh ranks a remote by its lowercased name, so `Upstream` comes first as `upstream` does.
  const rank = (name: string): number => {
    const at = REMOTE_ORDER.indexOf(name.toLowerCase());
    return at < 0 ? REMOTE_ORDER.length : at;
  };
  const ordered = [...urls.keys()].sort((a, b) => rank(a) - rank(b) || (a < b ? -1 : a > b ? 1 : 0));
  return ordered.map((name) => [name, urls.get(name) as string]);
}

/** [host, whether ssh must map it, the owner/repo] of a checkout's remote URL; undefined when it names no host. */
export function remoteParts(url: string): [host: string, ssh: boolean, repo: [string, string] | undefined] | undefined {
  const host = hostOf(url);
  if (host === undefined) return undefined;
  return [host, !url.includes("://") || url.trim().startsWith("ssh://"), remoteRepoOf(url)];
}

/** The repository a `gh api` call names, only through gh's placeholders or a GraphQL call's `owner` and `name`
 *  fields: an endpoint without placeholders is a path gh sends as it is, which may name a repository or none. */
async function apiRepo(
  args: readonly string[], after: readonly string[], env: EnvReader, checkout: (pick: CheckoutPick) => Promise<GhRepo | undefined>,
  defaultHost: () => Promise<string | undefined>,
): Promise<[string, boolean] | undefined> {
  const fields = new Map<string, [string, boolean]>();
  const typedValues: string[] = [];
  let endpoint: string | undefined;
  for (let at = 0; at < after.length; at++) {
    const arg = after[at] as string;
    const before = at > 0 ? after[at - 1] as string : "";
    let typed: boolean;
    let field: string;
    if (before in API_FIELDS) [typed, field] = [API_FIELDS[before] as boolean, arg];
    else if (["--field", "--raw-field"].includes(arg.split("=")[0] as string) && arg.includes("=")) {
      [typed, field] = [arg.startsWith("--field"), arg.slice(arg.indexOf("=") + 1)];
    } else if (["-f", "-F"].includes(arg.slice(0, 2)) && arg.length > 2) [typed, field] = [arg[1] === "F", arg.slice(2)];
    else {
      // The endpoint: the first word that is no option's value.
      if (endpoint === undefined && !arg.startsWith("-") && !TEXT_OPTIONS.has(before) && before !== "--hostname") endpoint = arg;
      continue;
    }
    const eq = field.indexOf("=");
    const [key, value] = eq < 0 ? [field, ""] : [field.slice(0, eq), field.slice(eq + 1)];
    if (typed) typedValues.push(value);
    if (["owner", "name", "query", "operationName"].includes(key)) fields.set(key, [value, typed]);
  }
  const host = await apiHost(args, defaultHost);
  if (!host) return undefined;
  const hasMark = (text: string): boolean => PLACEHOLDERS.some((mark) => text.includes(mark));
  const templated = endpoint !== undefined && hasMark(endpoint);
  let base: GhRepo | undefined;
  let fromCheckout = false;
  if (templated || typedValues.some(hasMark)) {
    // gh fills them from GH_REPO, else from the checkout's remote.
    const [named, known] = env("GH_REPO");
    if (!known) return undefined;
    [base, fromCheckout] = named ? [await namedRepo(named, defaultHost), false] : [await checkout("resolved"), true];
    // The request goes to the API host, so a repository on another host is not the one it reached.
    if (base === undefined || base[0].toLowerCase() !== host.toLowerCase()) return undefined;
  }
  const fill = ([value, typed]: [string, boolean]): string =>
    typed && base ? value.replaceAll("{owner}", base[1]).replaceAll("{repo}", base[2]) : value;
  let repo: string | undefined;
  const owner = fields.get("owner");
  const name = fields.get("name");
  if (templated) repo = endpointRepo(fill([endpoint as string, true]), host);
  else if (endpoint === "graphql" && owner !== undefined && name !== undefined && !fields.has("operationName")
    && !after.some((arg) => arg === "--input" || arg.startsWith("--input=")) && looksUpRepository(fields.get("query")?.[0] ?? "")) {
    // An operationName picks one of several operations, which may not be the one that looks the repository up;
    // with `--input` the body is that file, and the fields only go to the query string.
    repo = repoText([host, fill(owner), fill(name)]);
  }
  return repo === undefined ? undefined : [repo, fromCheckout];
}

/** The repository a REST endpoint addresses as `repos/OWNER/REPO/…`; undefined for any other path. */
function endpointRepo(endpoint: string, host: string): string | undefined {
  const parts = (endpoint.split("?")[0] as string).replace(/^\/+|\/+$/g, "").split("/");
  return parts.length >= 3 && parts[0] === "repos" ? repoText([host, parts[1] as string, parts[2] as string]) : undefined;
}

/** The host a `gh api` call talks to: `--hostname`, else gh's default host. */
async function apiHost(args: readonly string[], defaultHost: () => Promise<string | undefined>): Promise<string | undefined> {
  const [host, known] = option(args, ["--hostname"], false);
  if (host !== undefined || !known) return host;
  return defaultHost();
}

/** [the repository a gh call acted on, whether the checkout's remote decided it], in gh's own order: the one it
 *  names, else the checkout's for a command that acts on it; undefined when it acts on none or can't be told. */
export async function ghRepoOf(
  args: readonly string[], env: EnvReader, checkout: (pick: CheckoutPick) => Promise<GhRepo | undefined>,
  signedIn: () => Promise<boolean>,
): Promise<[string, boolean] | undefined> {
  // gh's default host: GH_HOST, else the one host hosts.yml holds, else github.com. A github.com login means
  // hosts.yml holds it, so it is not one enterprise host alone.
  const defaultHost = async (): Promise<string | undefined> => {
    const [host, known] = env("GH_HOST");
    if (!known || host !== undefined) return host;
    return await signedIn() ? "github.com" : undefined;
  };
  const [group, after] = subcommand(args);
  const [action, rest] = subcommand(after);
  // A help request acts on no repository; `-h` is the host under `gh auth` and the homepage under `gh repo create`
  // and `edit`. Either word as an option's value (`--title -h`) is that value.
  const helps = group === "auth" || (group === "repo" && ["create", "edit"].includes(action)) ? ["--help"] : ["--help", "-h"];
  if (args.some((arg, at) => helps.includes(arg) && !(at > 0 && TEXT_OPTIONS.has(args[at - 1] as string)))) return undefined;
  if (group === "api") return apiRepo(args, after, env, checkout, defaultHost);
  const [operand, known] = group === "repo" && REPO_OPERAND.has(action) ? repoOperand(rest) : [undefined, true];
  // These actions have no `-R`, so gh refuses a call that gives one.
  if (!known || (group === "repo" && REPO_OPERAND.has(action)
    && rest.some((arg) => arg === "-R" || arg === "--repo" || arg.startsWith("-R") || arg.startsWith("--repo=")))) return undefined;
  // GH_REPO steers only a command that would otherwise read the checkout, never `gh repo list` or `create`.
  let [named, readable] = operand !== undefined ? [operand, true]
    // Other `gh repo` actions' words are names or files (`gh repo deploy-key add keys/id.pub`), never the repository.
    : group === "repo" && !REPO_OPERAND.has(action) && action !== "create" ? option(args, ["-R", "--repo"], true)
      : callRepo(args, (name) => name === "GH_REPO" ? [undefined, true] : env(name));
  // gh reads GH_REPO only where it takes `-R`, which the operand actions don't.
  if (readable && named === undefined && onCheckout(args) && !(group === "repo" && REPO_OPERAND.has(action))) {
    [named, readable] = env("GH_REPO");
  }
  if (!readable) return undefined;
  if (named !== undefined) {
    const repo = await namedRepo(named, defaultHost);
    const text = repo === undefined ? undefined : repoText(repo);
    return text === undefined ? undefined : [text, false];
  }
  // `gh variable` and `gh secret` take gh's name order without set-default, and `gh secret` refuses more than one remote.
  const repo = onCheckout(args) ? await checkout(group === "secret" ? "single" : group === "variable" ? "named" : "resolved") : undefined;
  const text = repo === undefined ? undefined : repoText(repo);
  return text === undefined ? undefined : [text, true];
}
