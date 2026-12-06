import type { Table } from '@douyinfe/semi-ui';
import type { ComponentProps, ReactNode } from 'react';

import { PaginationFooter } from './PaginationFooter';
import { DataTable } from './DataTable';
import type { ColumnGrowth } from './tableLayout';

type SemiTableProps = ComponentProps<typeof Table>;

export interface RemoteTableProps<T extends object> {
  className?: string;
  scroll?: SemiTableProps['scroll'];
  columns: SemiTableProps['columns'];
  columnGrowth?: ColumnGrowth;
  dataSource: T[];
  rowKey: string;
  loading?: boolean;
  page: number;
  pageSize: number;
  pageSizeOptions?: readonly number[];
  total: number;
  onPageChange(page: number): void;
  onPageSizeChange?(pageSize: number): void;
  empty?: ReactNode;
  rowSelection?: SemiTableProps['rowSelection'];
  /** 行级属性钩子（如失败行色条）：只透传，不改变表格结构与分页。 */
  onRow?: SemiTableProps['onRow'];
}

export function RemoteTable<T extends object>(props: RemoteTableProps<T>) {
  return (
    <>
      <DataTable<T>
        className={props.className}
        scroll={props.scroll}
        columns={props.columns}
        columnGrowth={props.columnGrowth}
        dataSource={props.dataSource}
        rowKey={props.rowKey}
        loading={props.loading}
        pagination={false}
        empty={props.empty}
        rowSelection={props.rowSelection}
        onRow={props.onRow}
      />
      <PaginationFooter
        page={props.page}
        pageSize={props.pageSize}
        pageSizeOptions={props.pageSizeOptions}
        total={props.total}
        onPageChange={props.onPageChange}
        onPageSizeChange={props.onPageSizeChange}
      />
    </>
  );
}
