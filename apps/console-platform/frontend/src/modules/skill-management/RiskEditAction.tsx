import { Select } from '@douyinfe/semi-ui';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiErrorBody } from '../../api/client';
import { Tips } from '../../components/common/Tips';
import { normalizeSkillRisk, RiskBadge } from './RiskBadge';
import { updateSkill, type SkillListItem, type SkillRiskLevel } from './services/skills';

export interface RiskEditActionProps {
  skill: Pick<SkillListItem, 'id' | 'risk_level'>;
  onUpdated(next: SkillRiskLevel): void;
}

export function RiskEditAction(props: RiskEditActionProps) {
  const { t } = useTranslation();
  const [saving, setSaving] = useState(false);
  const current = normalizeSkillRisk(props.skill.risk_level);

  const submit = async (next: SkillRiskLevel): Promise<void> => {
    if (next === current) {
      return;
    }
    setSaving(true);
    try {
      const updated = await updateSkill(props.skill.id, { risk_level: next });
      const applied = normalizeSkillRisk(updated.risk_level ?? next);
      props.onUpdated(applied);
      Tips.success(t('skill.risk.updated', { risk: t(`skill.risk.${applied}`) }));
    } catch (error) {
      Tips.error(apiErrorBody(error)?.msg ?? t('skill.risk.updateFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <span data-testid="risk-edit-action" style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
      <RiskBadge risk={current} />
      <Select
        size="small"
        value={current}
        loading={saving}
        disabled={saving}
        aria-label={t('skill.risk.label')}
        style={{ width: 120 }}
        optionList={[
          { value: 'normal', label: t('skill.risk.normal') },
          { value: 'high', label: t('skill.risk.high') }
        ]}
        onChange={(value) => void submit(normalizeSkillRisk(String(value)))}
      />
    </span>
  );
}
