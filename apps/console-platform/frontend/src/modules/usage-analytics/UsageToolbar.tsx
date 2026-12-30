import { Input, Select } from '@douyinfe/semi-ui';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Period } from './Period';
import type { Summary } from './services/usage';
import { bandRange, type UsageScope, type Window } from './state';

export function UsageToolbar({ scope, bands, onApply }: {
  scope: UsageScope;
  bands: Summary['bands'];
  onApply(scope: UsageScope): void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState({
    band: scope.band, user: scope.user_keyword ?? '', agent: scope.agent_keyword ?? ''
  });
  const apply = (period: Window, values = draft) => onApply({
    ...period,
    user_keyword: values.user.trim() || undefined, agent_keyword: values.agent.trim() || undefined,
    band: values.band
  });
  const bandOptions = bands.map((band, index) => {
    const name = t(`usage.band${index}`);
    const range = bandRange(band.lower, bands[index + 1]?.lower);
    return {
      value: index,
      text: `${name} · ${range}`,
      label: <span className="usage-band-option">
        <span>{name}</span>
        <span className="usage-band-option-range">{range}</span>
      </span>
    };
  });
  return <form className="usage-query-form" onSubmit={event => {
    event.preventDefault();
    apply(scope);
  }}>
    <Select aria-label={t('usage.bandFilter')} placeholder={t('usage.bandFilter')} showClear
      data-testid="usage-filter-band" value={draft.band}
      optionList={bandOptions}
      renderSelectedItem={() => draft.band == null ? undefined : bandOptions[draft.band]?.text}
      onSelect={value => {
        if (typeof value === 'number') {
          const next = { ...draft, band: value };
          setDraft(next);
          apply(scope, next);
        }
      }}
      onClear={() => {
        const next = { ...draft, band: undefined };
        setDraft(next);
        apply(scope, next);
      }} />
    <Input aria-label={t('usage.userFilter')} placeholder={t('usage.userFilter')} value={draft.user} showClear
      maxLength={128} onChange={user => setDraft(current => ({ ...current, user }))}
      onKeyDown={event => { if (event.key === 'Enter') apply(scope); }} />
    <Input aria-label={t('usage.agentFilter')} placeholder={t('usage.agentFilter')} value={draft.agent} showClear
      maxLength={128} onChange={agent => setDraft(current => ({ ...current, agent }))}
      onKeyDown={event => { if (event.key === 'Enter') apply(scope); }} />
    <Period key={scope.start ? `${scope.start}/${scope.end}` : scope.days} value={scope} onChange={apply} />
  </form>;
}
