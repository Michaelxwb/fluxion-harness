import { Form } from '@douyinfe/semi-ui';
import type { FormApi } from '@douyinfe/semi-ui/lib/es/form';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { FormModal } from '../../components/common/FormModal';
import { isExportSkillKey, setUserScope } from './services/skills';

export interface SkillScopeModalProps {
  visible: boolean;
  skillId: string | null;
  skillKey: string;
  currentScope: 'ALL' | 'SELECTED';
  onCancel(): void;
  onSaved(): void;
}

export function SkillScopeModal(props: SkillScopeModalProps) {
  const { t } = useTranslation();
  const exportSkill = isExportSkillKey(props.skillKey);
  const initialScope = exportSkill ? 'SELECTED' : props.currentScope;
  const [saving, setSaving] = useState(false);
  const formApi = useRef<FormApi | null>(null);

  useEffect(() => {
    if (!props.visible) return;
    formApi.current?.reset();
    formApi.current?.setValues({ user_scope: initialScope });
  }, [props.visible, initialScope]);

  const submit = async (scope: unknown): Promise<void> => {
    if (!props.skillId || (scope !== 'SELECTED' && scope !== 'ALL')) return;
    if (exportSkill && scope === 'ALL') return;
    setSaving(true);
    try {
      await setUserScope(props.skillId, scope);
      props.onSaved();
    } catch {
      // 错误由 ApiClient 展示
    } finally {
      setSaving(false);
    }
  };

  return (
    <FormModal
      visible={props.visible}
      width={480}
      title={t('skill.scope.changeTitle')}
      okText={t('common.save')}
      confirmLoading={saving}
      onOk={() => formApi.current?.submitForm()}
      onCancel={props.onCancel}
      getFormApi={api => { formApi.current = api; }}
      onSubmit={values => void submit(values.user_scope)}
    >
      <Form.Select
        field="user_scope"
        label={t('skill.columns.userScope')}
        initValue={initialScope}
        onSelect={value => formApi.current?.setValue('user_scope', value)}
        extraText={exportSkill ? t('skill.scope.exportChangeHint') : t('skill.scope.changeHint')}
        optionList={[
          { value: 'SELECTED', label: t('skill.scope.selected') },
          ...(exportSkill ? [] : [{ value: 'ALL', label: t('skill.scope.all') }])
        ]}
      />
    </FormModal>
  );
}
