import { Tag } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';

import type { SkillRiskLevel } from './services/skills';

/** 缺失/非法风险标记统一按 high 展示（与后端读取、运行期 fail-safe 口径一致）。 */
export function normalizeSkillRisk(value: string | null | undefined): SkillRiskLevel {
  return value === 'normal' ? 'normal' : 'high';
}

export interface RiskBadgeProps {
  risk?: string | null;
}

export function RiskBadge(props: RiskBadgeProps) {
  const { t } = useTranslation();
  const level = normalizeSkillRisk(props.risk);
  return (
    <Tag color={level === 'high' ? 'red' : 'grey'} data-testid={`skill-risk-${level}`}>
      {t(`skill.risk.${level}`)}
    </Tag>
  );
}
