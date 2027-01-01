import { Button, Spin, Table, Tabs, Tag } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useAuth } from '../../auth/AuthContext';
import { DetailGrid } from '../../components/common/DetailGrid';
import { DetailSideSheet } from '../../components/common/DetailSideSheet';
import { DateTimeText } from '../../components/common/DateTimeText';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';
import { PaginationFooter } from '../../components/common/PaginationFooter';
import {
  getSkill,
  isExportSkillKey,
  listArtifacts,
  listSkillAgents,
  type SkillAgentItem,
  type SkillArtifactDetail,
  type SkillDetail,
  type SkillListItem
} from './services/skills';
import { RiskBadge } from './RiskBadge';
import { RiskEditAction } from './RiskEditAction';
import { SelectedUserTable } from './SelectedUserTable';
import { SkillArtifactDetailModal } from './SkillArtifactDetailModal';
import { SkillArtifactDownloadButton } from './SkillArtifactDownloadButton';
import { SkillContent } from './SkillContent';
import { SkillDetailHeading } from './SkillDetailHeading';
import { SkillPlatforms } from './SkillPlatforms';
import { SkillReviewPanel } from './SkillReviewPanel';
import { SkillReviewStatusTag } from './SkillReviewStatusTag';
import { SkillSourceTag } from './SkillSourceTag';

export interface SkillDetailSideSheetProps {
  skill: SkillListItem | null;
  onCancel(): void;
  reloadKey?: number;
  onSkillMutated?(): void;
  /** 管理员才可审批/下载；普通用户只读详情。 */
  canManage?: boolean;
  /** 从列表“审批”入口打开时直达 review Tab。 */
  initialTab?: string;
}

const DETAIL_PAGE_SIZE = 15;

function SkillAgentsTable(props: { skillId: string }) {
  const { t } = useTranslation();
  const [items, setItems] = useState<SkillAgentItem[]>([]);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DETAIL_PAGE_SIZE);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const result = await listSkillAgents(props.skillId, { page, page_size: pageSize });
      setItems(result.items);
      setTotal(result.total);
      setFailed(false);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, [page, pageSize, props.skillId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  if (failed) {
    return <ErrorState onRetry={() => void reload()} />;
  }

  return (
    <div data-testid="skill-agents">
      <Table<SkillAgentItem>
        rowKey="agent_id"
        loading={loading}
        pagination={false}
        dataSource={items}
        empty={<EmptyState title={t('skill.agents.empty')} />}
        columns={[
          { title: t('skill.agents.agentName'), dataIndex: 'name' },
          { title: t('skill.agents.agentKey'), dataIndex: 'key' },
          {
            title: t('skill.columns.enabled'),
            dataIndex: 'enabled',
            render: (value: boolean) => (
              <Tag color={value ? 'green' : 'grey'}>
                {t(value ? 'common.status.enabled' : 'common.status.disabled')}
              </Tag>
            )
          },
          { title: t('skill.agents.sortOrder'), dataIndex: 'sort_order' },
          {
            title: t('skill.agents.boundAt'),
            dataIndex: 'create_time',
            render: (value: string) => <DateTimeText value={value} />
          }
        ]}
      />
      <PaginationFooter
        page={page}
        pageSize={pageSize}
        total={total}
        onPageChange={setPage}
        onPageSizeChange={(size) => {
          setPageSize(size);
          setPage(1);
        }}
      />
    </div>
  );
}

export function SkillDetailSideSheet(props: SkillDetailSideSheetProps) {
  const { account } = useAuth();
  if (!account || !props.skill) return null;
  const canManage = props.canManage === true && account.role === 'ADMIN';
  const identity = `${account.id}:${props.skill.id}:${canManage}`;
  return <SkillDetails key={identity} {...props} skill={props.skill} canManage={canManage} />;
}

type ActiveSkill = SkillDetailSideSheetProps & { skill: SkillListItem; canManage: boolean };

function useSkillDetail(props: ActiveSkill) {
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  // 挂载即读取，避免 layout effect 在表格挂载期间同步翻转首帧状态。
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [artifacts, setArtifacts] = useState<SkillArtifactDetail[]>([]);
  const [artifactPage, setArtifactPage] = useState(1);
  const [artifactTotal, setArtifactTotal] = useState(0);
  const [artifactDetailId, setArtifactDetailId] = useState<string | null>(null);
  const requestSeq = useRef(0);
  const skillId = props.skill.id;
  const reload = useCallback(async () => {
    const current = ++requestSeq.current;
    setLoading(true);
    try {
      const [loaded, page] = await Promise.all([
        getSkill(skillId),
        listArtifacts(skillId, { page: artifactPage, page_size: DETAIL_PAGE_SIZE })
      ]);
      if (current !== requestSeq.current) return;
      if (loaded.id !== skillId) throw new Error('Skill identity mismatch');
      setDetail(loaded);
      setArtifacts(page.items);
      setArtifactTotal(page.total);
      setFailed(false);
    } catch {
      if (current !== requestSeq.current) return;
      setDetail(null);
      setArtifacts([]);
      setFailed(true);
    } finally {
      if (current === requestSeq.current) setLoading(false);
    }
  }, [skillId, artifactPage]);
  useLayoutEffect(() => {
    void reload();
    return () => { requestSeq.current++; };
  }, [reload, props.reloadKey]);
  const changed = () => { void reload(); props.onSkillMutated?.(); };
  return {
    detail, setDetail, failed, loading, artifacts, artifactPage, setArtifactPage, skillId,
    artifactTotal, artifactDetailId, setArtifactDetailId, reload, changed, props
  };
}

type SkillView = ReturnType<typeof useSkillDetail>;

function SkillBasic({ state, detail }: { state: SkillView; detail: SkillDetail }) {
  const { t } = useTranslation();
  const { props, setDetail, skillId } = state;
  const { canManage } = props;
  return (
    <>
      <div className="detail-section-title">{t('skill.detail.tabs.basic')}</div>
      <DetailGrid
        items={[
          { label: t('skill.form.key'), value: detail.key },
          { label: t('skill.form.name'), value: detail.name },
          { label: t('skill.columns.source'), value: <SkillSourceTag source={detail.source} /> },
          { label: t('skill.columns.author'), value: detail.author ?? '-' },
          { label: t('skill.columns.reviewStatus'), value: <SkillReviewStatusTag status={detail.review_status} /> },
          {
            label: t('skill.columns.risk'),
            value: canManage ? (
              <RiskEditAction
                skill={{ id: skillId, risk_level: detail.risk_level }}
                onUpdated={(next) => {
                  setDetail((prev) => (prev ? { ...prev, risk_level: next } : prev));
                  props.onSkillMutated?.();
                }}
              />
            ) : (
              <RiskBadge risk={detail.risk_level} />
            )
          },
          { label: t('skill.columns.platforms'), value: <SkillPlatforms platforms={detail.platforms} /> },
          { label: t('skill.columns.currentVersion'), value: detail.current_version ?? '-' },
          { label: t('skill.columns.executionMode'), value: detail.execution_mode ?? '-' },
          {
            label: t('skill.columns.userScope'),
            value: detail.user_scope === 'ALL' && isExportSkillKey(detail.key)
              ? t('skill.detail.scopeExportAllNotice')
              : t(`skill.scope.${detail.user_scope.toLowerCase()}`)
          },
          {
            label: t('skill.columns.enabled'),
            value: t(`common.status.${detail.enabled ? 'enabled' : 'disabled'}`)
          },
          { label: t('skill.detail.agentCount'), value: detail.agent_count },
          { label: t('skill.detail.userCount'), value: detail.user_count }
        ]}
      />
      <div className="detail-hint">{t('skill.platforms.hint')}</div>
      <SkillContent key={detail.current_artifact_id ?? detail.id}
        description={detail.description} source={detail.current_artifact?.instructions ?? ''} />
    </>
  );
}

function ArtifactRow({ state, artifact }: { state: SkillView; artifact: SkillArtifactDetail }) {
  const { t } = useTranslation();
  const { detail, skillId, setArtifactDetailId, props: { canManage } } = state;
  return (
    <li
      style={{ padding: '8px 0', borderBottom: '1px solid var(--semi-color-border)' }}
    >
      <Button
        theme="borderless"
        data-testid={`artifact-link-${artifact.version}`}
        onClick={() => setArtifactDetailId(artifact.artifact_id)}
      >
        {artifact.version}
      </Button>
      {artifact.version === detail?.current_version ? (
        <span style={{ marginLeft: 8, color: 'var(--semi-color-primary)' }}>
          {t('skill.artifact.current')}
        </span>
      ) : null}
      <span style={{ marginLeft: 16, color: 'var(--semi-color-text-2)' }}>
        <DateTimeText value={artifact.create_time} />
      </span>
      <span style={{ marginLeft: 12 }}>
        <SkillReviewStatusTag status={artifact.review_status} />
      </span>
      <span style={{ marginLeft: 8 }}>
        <SkillArtifactDownloadButton
          skillId={skillId}
          artifactId={artifact.artifact_id}
          version={artifact.version}
          disabled={!canManage}
        />
      </span>
    </li>
  );
}

function ArtifactList({ state }: { state: SkillView }) {
  const { t } = useTranslation();
  const { failed, reload, artifacts, artifactPage, artifactTotal, setArtifactPage } = state;
  if (failed) return <ErrorState onRetry={() => void reload()} />;
  if (!artifacts.length) {
    return <EmptyState title={t('common.empty')} description={t('skill.artifact.emptyHint')} />;
  }
  return (
    <>
      <ul style={{ listStyle: 'none', padding: 0 }} data-testid="artifact-list">
        {artifacts.map(artifact => <ArtifactRow key={artifact.artifact_id} state={state} artifact={artifact} />)}
      </ul>
      <PaginationFooter page={artifactPage} pageSize={DETAIL_PAGE_SIZE}
        total={artifactTotal} onPageChange={setArtifactPage} />
    </>
  );
}

function Review({ state }: { state: SkillView }) {
  const { t } = useTranslation();
  const { failed, reload, loading, detail, artifacts, props: { canManage } } = state;
  if (failed) return <ErrorState onRetry={() => void reload()} />;
  if (loading) return <Spin />;
  const pending = artifacts.find(artifact => artifact.review_status === 'PENDING');
  return pending && detail ? (
    <SkillReviewPanel skill={detail} artifact={pending} canReview={canManage} onReviewed={state.changed} />
  ) : (
    <EmptyState title={t('skill.review.empty')} description={t('skill.review.emptyHint')} />
  );
}

function SkillDetails(props: ActiveSkill) {
  const { t } = useTranslation();
  const state = useSkillDetail(props);
  const { detail, failed, reload, loading, skillId, artifactDetailId, setArtifactDetailId } = state;
  const [activeTab, setActiveTab] = useState(props.initialTab ?? 'basic');
  const { setArtifactPage } = state;
  useEffect(() => {
    setActiveTab(props.initialTab ?? 'basic');
    setArtifactPage(1);
  }, [props.initialTab, setArtifactPage]);
  const currentVersion = detail?.current_version ?? props.skill.current_version;
  const error = failed && <ErrorState onRetry={() => void reload()} />;
  return (
    <>
      <DetailSideSheet visible activeTab={activeTab} onTabChange={setActiveTab} onCancel={props.onCancel}
        title={<SkillDetailHeading name={detail?.name ?? props.skill.name}
          userScope={detail?.user_scope ?? props.skill.user_scope}
          skillKey={detail?.key ?? props.skill.key} />}
        subtitle={currentVersion ? `${props.skill.key} · v${currentVersion}` : props.skill.key}
      >
        <Tabs.TabPane itemKey="basic" tab={t('skill.detail.tabs.basic')}>
          {error || (loading ? <Spin /> : detail ? <SkillBasic state={state} detail={detail} />
            : <EmptyState title={t('common.empty')} />)}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="artifacts" tab={t('skill.detail.tabs.artifacts')}>
          <div className="detail-section-title">{t('skill.detail.tabs.artifacts')}</div>
          <ArtifactList state={state} />
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="review" tab={t('skill.review.tab')}>
          <div className="detail-section-title">{t('skill.review.tab')}</div>
          <Review state={state} />
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="agents" tab={t('skill.detail.tabs.agents')}>
          <div className="detail-section-title">{t('skill.detail.tabs.agents')}</div>
          <SkillAgentsTable skillId={skillId} />
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="users" tab={t('skill.detail.tabs.users')}>
          <div className="detail-section-title">{t('skill.detail.tabs.users')}</div>
          {error || (detail ? (
            <SelectedUserTable skillId={skillId} skillKey={detail.key} canManage={props.canManage}
              userScope={detail.user_scope} onChanged={state.changed} />
          ) : <Spin />)}
        </Tabs.TabPane>
      </DetailSideSheet>
      <SkillArtifactDetailModal visible={artifactDetailId !== null} skillId={skillId}
        artifactId={artifactDetailId} onCancel={() => setArtifactDetailId(null)} />
    </>
  );
}
