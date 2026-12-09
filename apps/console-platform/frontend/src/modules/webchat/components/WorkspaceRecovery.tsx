import { Button, Modal, Spin } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { DateTimeText } from '../../../components/common/DateTimeText';
import { useTranslation } from 'react-i18next';

import { canRetry, workspaceAction, type Listing, type Plan, type Receipt, type UsageReport } from '../services/workspaceRecovery';

const resultKeys: Record<Receipt['results'][string], string> = {
  deleted: 'chat.space.deleted',
  absent: 'chat.space.absent',
  changed: 'chat.space.changed',
  unavailable: 'chat.space.unavailable'
};
const reasonKeys: Record<NonNullable<UsageReport['reason']>, string> = {
  user_size: 'chat.space.user_size',
  user_files: 'chat.space.user_files',
  workspace_size: 'chat.space.workspace_size',
  workspace_files: 'chat.space.workspace_files'
};

interface Props { conversation: string; startOpen: boolean; onReturn: () => void }

export function WorkspaceRecovery({ conversation, startOpen, onReturn }: Props) {
  const { t, i18n } = useTranslation();
  const numberFormat = new Intl.NumberFormat(i18n.resolvedLanguage);
  const [open, setOpen] = useState(startOpen);
  const [directory, setDirectory] = useState('.');
  const [page, setPage] = useState(1);
  const [listing, setListing] = useState<Listing>();
  const [selection, setSelection] = useState<string[]>([]);
  const [plan, setPlan] = useState<Plan>();
  const [receipt, setReceipt] = useState<Receipt>();
  const [report, setReport] = useState<UsageReport>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const generation = useRef(0);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const token = ++generation.current;
    if (!open) return;
    setListing(undefined);
    setError(false);
    setBusy(true);
    workspaceAction<Listing>(conversation, { action: 'list', directory, page })
      .then(result => { if (token === generation.current) setListing(result); })
      .catch(() => { if (token === generation.current) setError(true); })
      .finally(() => { if (token === generation.current) setBusy(false); });
    return () => { generation.current++; };
  }, [conversation, open, directory, page, revision]);

  async function act(action: 'preview' | 'confirm' | 'cancel' | 'recount') {
    const token = ++generation.current;
    setBusy(true);
    setError(false);
    try {
      if (action === 'preview') {
        const value = await workspaceAction<Plan>(conversation, { action, paths: selection });
        if (token === generation.current) setPlan(value);
      } else if (action === 'recount') {
        setReport(undefined);
        const { usage } = await workspaceAction<{ usage: UsageReport }>(conversation, { action });
        if (token === generation.current) {
          setReport(usage);
          setReceipt(previous => previous && { ...previous, usage_pending: false });
        }
      } else {
        const result = await workspaceAction<Receipt>(conversation, { action, plan_id: plan?.plan_id });
        if (token !== generation.current) return;
        setPlan(undefined);
        setSelection([]);
        if (action === 'confirm') {
          setReceipt(result);
          setReport(result.usage);
          setRevision(n => n + 1);
        }
      }
    } catch {
      if (token === generation.current) setError(true);
    } finally {
      if (token === generation.current) setBusy(false);
    }
  }

  function navigate(path: string) {
    setDirectory(path);
    setSelection([]);
    setPage(1);
  }
  function close() {
    generation.current++;
    setOpen(false);
    setSelection([]);
    setPlan(undefined);
    setReport(undefined);
    setReceipt(undefined);
  }
  return <>
    <Button onClick={() => setOpen(true)}>{t('chat.space.manage')}</Button>
    <Modal visible={open} title={t('chat.space.manage')} onCancel={close} footer={null}
      style={{ width: 'min(95vw, 680px)' }} bodyStyle={{ maxHeight: '70vh', overflow: 'auto', overflowWrap: 'anywhere' }}>
      {busy && <Spin />}
      {error && <p>{t('chat.space.error')} <Button onClick={() => setRevision(n => n + 1)}>{t('common.refresh')}</Button></p>}
      {plan ? <>
        <p>{t('chat.space.confirmSummary', { count: plan.paths.length, size: plan.estimated_bytes })}</p>
        <ul>{plan.paths.map(path => <li key={path}>{path}</li>)}</ul>
        <Button type="danger" disabled={busy} onClick={() => void act('confirm')}>{t('chat.space.confirm')}</Button>
        <Button disabled={busy} onClick={() => void act('cancel')}>{t('chat.space.cancel')}</Button>
      </> : <>
        <p>{directory}</p>
        {directory !== '.' && <Button disabled={busy} onClick={() => navigate(directory.split('/').slice(0, -1).join('/') || '.')}>{t('chat.space.parent')}</Button>}
        <ul>{listing?.items.map(file => <li key={file.path}>
          {file.kind === 'directory'
            ? <Button theme="borderless" disabled={busy} onClick={() => navigate(file.path)}>{file.path}</Button>
            : <label><input type="checkbox" checked={selection.includes(file.path)} disabled={busy}
                onChange={e => setSelection(e.target.checked ? [...selection, file.path] : selection.filter(p => p !== file.path))} /> {file.path}</label>}
          {' · '}{numberFormat.format(file.size)} B{' · '}<DateTimeText value={file.modified_ns / 1e6} />
        </li>)}</ul>
        {listing && listing.total > listing.page_size && <>
          <Button disabled={busy || page === 1} onClick={() => setPage(page - 1)}>{t('chat.space.prev')}</Button>
          <Button disabled={busy || page * listing.page_size >= listing.total} onClick={() => setPage(page + 1)}>{t('chat.space.next')}</Button>
        </>}
        <Button disabled={busy || !selection.length} onClick={() => void act('preview')}>{t('chat.space.preview')}</Button>
        <Button disabled={busy} onClick={() => void act('recount')}>{t('chat.space.recount')}</Button>
      </>}
      {receipt && <ul>{Object.entries(receipt.results).map(([path, state]) => <li key={path}>{path} · {t(resultKeys[state])}</li>)}</ul>}
      {receipt?.usage_pending && <p>{t('chat.space.pending')}</p>}
      {report && <>
        <p>{t('chat.space.usage', { before: report.before.size_bytes, current: report.current.size_bytes,
          limit: report.limits.workspace_bytes, oldCount: report.before.file_count, count: report.current.file_count,
          fileLimit: report.limits.file_limit, user: report.user.size_bytes, userLimit: report.limits.user_bytes, userCount: report.user.file_count })}</p>
        {report.reason && <p>{t(reasonKeys[report.reason])}</p>}
        {canRetry(report) && <Button onClick={() => { close(); onReturn(); }}>{t('chat.space.retry')}</Button>}
      </>}
    </Modal>
  </>;
}
