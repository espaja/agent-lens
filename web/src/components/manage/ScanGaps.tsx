import { useLocale } from "../../i18n/locale";
import type { CheckupGaps } from "../../types/checkup";

type Failure = NonNullable<CheckupGaps["scanFailures"]>[number];

function reason(failure: Failure, zh: boolean) {
  if (failure.scope === "config_parse") {
    const { sizeNowBytes, limitBytes } = failure;
    if (sizeNowBytes != null && limitBytes && sizeNowBytes > limitBytes) {
      const size = (sizeNowBytes / (1024 * 1024)).toFixed(2);
      const limit = Math.round(limitBytes / 1024);
      const now = zh
        ? `当前文件为 ${size} MiB，超过 ${limit} KiB 的单文件上限。按当前大小重扫仍会跳过。`
        : `The file is now ${size} MiB, above the ${limit} KiB limit. A scan at this size will skip it.`;
      if (failure.error === "file_too_large") return now;
      return (
        now +
        (zh
          ? "上次快照只记录了读取失败，未记录当时的大小。"
          : " The last snapshot recorded a read failure without the size at that time.")
      );
    }
    if (failure.error === "file_too_large")
      return zh
        ? "上次扫描时，文件超过了 512 KiB 的单文件读取上限。"
        : "The file exceeded the 512 KiB limit at scan time.";
    if (failure.error === "file_read_failed")
      return zh
        ? "文件读取失败。请先核对文件大小和读取权限，单个文件上限为 512 KiB。"
        : "File unreadable. Check its size and read permissions. The limit is 512 KiB per file.";
  }
  return failure.error || (zh ? "没有记录失败原因。" : "No reason recorded.");
}

export function ScanGaps({ data, expanded = false }: { data: CheckupGaps; expanded?: boolean }) {
  const zh = useLocale() === "zh-CN";
  const failures = data.scanFailures ?? [];
  const unverified = data.weeklyDelta?.unverifiedCount ?? 0;
  const count = Math.max(
    failures.length,
    data.summary?.scanFailureCount ?? 0,
    data.weeklyDelta?.scanFailureCount ?? 0,
  );
  if (!count && !unverified && !data.summary?.scanIncomplete && !data.weeklyDelta?.scanIncomplete)
    return null;
  return (
    <details className="chk-fold chk-failures" open={expanded} data-slot="checkup-scan-incomplete-banner">
      <summary>
        {count
          ? zh
            ? `${count} 项未查完`
            : `${count} incomplete ${count === 1 ? "check" : "checks"}`
          : zh
            ? "扫描不完整"
            : "Incomplete scan"}
        {count === 1 && failures[0]?.displayPath && (
          <span> · {failures[0].displayPath.split("/").pop()}</span>
        )}
      </summary>
      {!!unverified && (
        <p>
          {zh
            ? `此前有 ${unverified} 项尚未复核，未计为已解决。`
            : `${unverified} earlier findings remain unverified and are not marked resolved.`}
        </p>
      )}
      {failures.map((item, index) => (
        <div key={index} className="chk-failure">
          <strong>{item.displayPath || item.repoRoot || item.scope}</strong>
          <span>{reason(item, zh)}</span>
        </div>
      ))}
      {(!failures.length || failures.length < count) && (
        <p>{zh ? "这份快照缺少部分失败明细。" : "Some failure details are unavailable in this snapshot."}</p>
      )}
    </details>
  );
}
