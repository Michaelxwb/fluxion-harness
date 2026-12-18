import { CopyButton } from './CopyButton';

export interface CopyableTextProps {
  /** 单元格展示文本（可为短 id 等截断值）。 */
  display: string;
  /** 悬停 title 与复制内容：始终是完整值。 */
  full: string;
  copyLabel?: string;
  /** 提供时把展示文本渲染成链接，点击在新标签页打开；为空则维持纯文本。 */
  href?: string;
}

/** 列表实体单元格的通用文本：`title` 与复制都取完整值，展示可截断。 */
export function CopyableText({ display, full, copyLabel, href }: CopyableTextProps) {
  return (
    <span className="copyable-text" title={full}>
      {href ? (
        <a href={href} target="_blank" rel="noopener noreferrer">
          {display}
        </a>
      ) : (
        <span>{display}</span>
      )}
      <CopyButton value={full} label={copyLabel} />
    </span>
  );
}
