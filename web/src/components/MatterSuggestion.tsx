import { useMemo, useState } from "react";
import { ArrowUpRight, Link2, X } from "lucide-react";
import { claimMatterCandidates } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem } from "../types/matters";
import { matterError } from "../utils/matterCopy";

type Props = {
  item: { id: string; title: string };
  project?: string;
  candidates: MatterProfileItem[];
  onMatter?: (code: string) => void;
  onRefresh: () => void;
};

function words(text: string) {
  return text
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim();
}

function containsName(title: string, name: string) {
  // Require a whole project name. Short abbreviations and ordinary substrings
  // such as 'pi' in 'pipeline' do not identify an ongoing matter.
  if (/\p{Script=Han}/u.test(name)) return name.length >= 3 && title.includes(name);
  if (name.length < 4 || !/[a-z]/.test(name)) return false;
  return (" " + title.replace(/\p{Script=Han}/gu, " ") + " ").includes(" " + name + " ");
}

function suggest({ item, project, candidates }: Pick<Props, "item" | "project" | "candidates">) {
  const title = words(item.title);
  const folder = words(project ?? "");
  const matches = [];
  for (const matter of candidates) {
    if (matter.statusGate !== "active" || matter.linkedSessionIds?.includes(item.id)) continue;
    const titles = [matter.displayTitle, matter.seedText, ...Object.values(matter.copy?.displayTitle ?? {})];
    const exact = titles.some((value) => value && words(value).length >= 4 && words(value) === title);
    const groups = [
      matter.projectGroup,
      ...Object.values(matter.copy?.projectGroup ?? {}),
      ...(matter.repoLabels ?? []),
      ...(matter.repos ?? []).map((path) => path.split("/").filter(Boolean).at(-1)),
    ];
    let best = exact ? 4 : 0;
    let reason = "";
    for (const group of groups) {
      if (!group) continue;
      const name = words(group);
      if (
        !name ||
        /^(?:code|projects?|workspace|home|default|personal|work|tools|untitled|项目|工具|其他|默认|未分组)$/.test(
          name,
        )
      )
        continue;
      const inTitle = containsName(title, name);
      const sameFolder = name === folder && name.length >= 3;
      const score = (inTitle ? 2 : 0) + (sameFolder ? 1 : 0);
      if (score > best) {
        best = score;
        reason = group;
      }
    }
    if (best) matches.push({ matter, reason, score: best });
  }
  matches.sort((a, b) => b.score - a.score);
  // Never rank indistinguishable topics by recency, pin state or arbitrary order.
  const best = matches[0];
  return best ? matches.filter((m) => m.score === best.score) : [];
}

export function MatterSuggestion({ item, project, candidates, onMatter, onRefresh }: Props) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const options = useMemo(() => suggest({ item, project, candidates }), [item, project, candidates]);
  const [choice, choose] = useState("");
  const [dismissed, dismiss] = useState(false);
  const [saving, save] = useState(false);
  const [failure, fail] = useState<unknown>();
  const [confirmed, confirm] = useState(false);
  if (!options.length || dismissed) return null;
  const selected = options.length === 1 ? options[0] : options.find((o) => o.matter.code === choice);
  const why = selected ?? options[0];
  const reason =
    why.score === 4
      ? zh
        ? "同名事项"
        : "Matching title"
      : why.score === 2
        ? (zh ? "标题包含 " : "Title mentions ") + why.reason
        : (zh ? "同一项目 · " : "Same project · ") + why.reason;
  const link = async () => {
    if (!selected || saving || confirmed) return;
    save(true);
    fail(undefined);
    try {
      const result = await claimMatterCandidates(selected.matter.code, {
        sessions: [{ sessionId: item.id }],
      });
      if (!result.ok) throw Error("Could not link this session");
      confirm(true);
      onRefresh();
    } catch (error) {
      fail(error);
    } finally {
      save(false);
    }
  };
  return (
    <section className="review-suggestion" data-slot="suggested-matter">
      <div className="review-line">
        <h2>
          <Link2 size={15} />
          {zh ? "建议关联" : "Suggested matter"}
        </h2>
        <button
          type="button"
          className="review-dismiss"
          disabled={saving}
          onClick={() => dismiss(true)}
          aria-label={zh ? "本次忽略建议" : "Dismiss suggestion"}
        >
          <X size={14} />
        </button>
      </div>
      {options.length > 1 ? (
        <select
          value={selected?.matter.code ?? ""}
          disabled={saving || confirmed}
          aria-label={zh ? "选择匹配的事项" : "Choose a matching matter"}
          onChange={(e) => {
            choose(e.target.value);
            fail(undefined);
          }}
        >
          <option value="">
            {zh ? "选择事项" : "Choose matter"} · {options.length}
          </option>
          {options.map(({ matter }) => (
            <option key={matter.id} value={matter.code}>
              {matter.displayTitle}
            </option>
          ))}
        </select>
      ) : (
        selected &&
        (onMatter ? (
          <button
            type="button"
            className="review-suggest-title"
            onClick={() => onMatter(selected.matter.code)}
          >
            {selected.matter.displayTitle}
            <ArrowUpRight size={13} aria-hidden="true" />
          </button>
        ) : (
          <strong>{selected.matter.displayTitle}</strong>
        ))
      )}
      <div className="review-line">
        <small>{reason}</small>
        <button
          className="review-link-matter"
          data-action="link-suggestion"
          disabled={!selected || saving || confirmed}
          onClick={() => void link()}
          type="button"
        >
          {confirmed ? (zh ? "已关联" : "Linked") : saving ? "…" : zh ? "关联" : "Link"}
        </button>
      </div>
      {!!failure && <p role="alert">{matterError(failure, locale)}</p>}
    </section>
  );
}
