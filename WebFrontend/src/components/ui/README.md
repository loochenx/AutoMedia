# AutoMedia UI

局部源码组件，使用 shadcn/ui 的 new-york registry、Radix Slot、CVA 和 Tailwind CSS 4。上游许可见 LICENSE.md。组件属于本仓库；更新时逐项对比上游源码，不直接覆盖业务适配。

- 编译入口：Vite Tailwind 插件；组件别名配置于 components.json 和两个 TS 配置。设计颜色复用 styles/tokens.css，从 styles/shadcn-theme.css 映射到 shadcn 语义颜色。未引入全局 Preflight；应用本身已经维护基础重置。
- 操作：Button 默认是主操作；普通操作使用 outline，次要使用 ghost，危险使用 destructive。保留原生 type/ref/disabled/aria-*；表单中非提交操作须传 type="button"。导航用 Button asChild 包装单个 Link，不嵌套交互元素。所有支持宽度保留至少 44px 命中区。
- 表单：输入框、Textarea、NativeSelect、NativeCheckbox、NativeRadio 保留原生提交、浏览器选择器、ref 和事件。受控搜索使用 shared/ui 的 ImeInput，避免中文未选字时刷新 URL。
- 表面层级：页面用 background、卡片用 card、浮层用 popover。同一卡片内的只读分组优先用间距或分割线；原生 fieldset/legend 只表达分组，不自动加框。
- 展示：使用 Status（Badge + 原有状态语义）、ActionNotice（Alert）、Card；不把操作中当库存状态，也不要为已有标题增加说明或卡片包装。
- 弹层：使用 shared/ui 的 Dialog、MoreMenu、useConfirm。原生 dialog 的顶层、草稿保护、手机安全区和还原焦点仍由现有适配层负责；关闭、确认、返回和菜单项均使用同一 Button，不为风格迁移重写表单/任务状态机。
- 验收：用真实浏览器跑合成任务，验证待办/确认/状态反馈/详情返回、真实命中面积、键盘焦点、所有可达路由和窄屏命中区。不能以“看到新组件”等同于业务动作成功。前端迁移不授权调用 115 或修改生产数据。

来源：https://ui.shadcn.com/docs/installation/vite ，https://ui.shadcn.com/r/styles/new-york-v4/button.json 及同系列 badge/input/textarea/native-select。

## 覆盖范围与保留项

媒体库（含人工入库、历史和洗版）、订阅（含搜索、TMDB、详情、缺集）、资源（含转存、云文件和回收）、任务（含队列、历史、决策弹窗）与系统（含各配置子页）、登录使用同一基础层。具体验收以浏览器报告为准，不将“引入依赖”或静态扫描当作点击验收。

| 类别 | 基础件/适配层 | 保留的行为 |
| --- | --- | --- |
| 操作、菜单、分页 | Button、PosterLink；MoreMenu、PageActions、LoadMore、OffsetPager | 链接依旧是链接；海报卡是单个焦点，可新标签页打开并保留返回定位；小屏菜单使用原生模态底层 |
| 输入与选择 | Label、Input/ImeInput、Textarea、NativeSelect、NativeCheckbox/NativeRadio、SwitchField | label 关联、中文候选字、系统选择器、键盘操作和提交流程 |
| 卡片与分组 | Card、CardSection、Stat | 独立统计用 article；有标题的面板保留 section；普通行、业务结果和列表不强套 Card |
| 状态与反馈 | Badge/Status、Alert/AlertBanner、Empty、Loading、ActionNotice、ErrorState；JobTracker | 保留结果、读屏与原操作回执；单行事实或字段错误用原生文本，不再给每条消息套框 |
| 标签和筛选 | Tabs、SegmentedFilter、FilterBar、路由导航 | 真正的标签页用方向键/tabpanel；筛选用 aria-pressed；跨路由仍是带当前位置的链接 |
| 弹窗和抽屉 | NativeDialog → Dialog、useConfirm、MoreMenu | Esc、焦点还原、草稿确认、层级、安全区和底部点击区 |
| 表格与披露 | Table（原生 thead/th/scope）及原生 details/summary | 按行列读表、展开收起；不因统一样式增加容器或模拟控件 |

保留 styles/tokens.css 以及布局、海报比例、业务行、状态配色、窄屏/触控与键盘样式：这些不是另一套组件库。通用旧按钮类不再参与产品界面。设计边界测试防止业务页面直接写裸按钮、表单控件、弹窗、表格和 label。
