import { HeartHandshake } from 'lucide-react';
import type { SettingsModuleDefinition } from '../../registry/types';
import { RelationSettingsModule } from './RelationSettingsModule';

/** 关系层用户可见面板——排在「个人上下文」之后。 */
export const relationSettingsModule: SettingsModuleDefinition = {
  id: 'relation',
  titleKey: 'settingsPanel.categories.relation',
  icon: HeartHandshake,
  sections: [
    {
      id: 'relation',
      separatedRows: true,
      items: [{ id: 'relation-panel', component: 'custom', render: RelationSettingsModule }],
    },
  ],
};
