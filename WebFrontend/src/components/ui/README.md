# AutoMedia UI

局部源码组件，使用 shadcn/ui 的 new-york registry、Radix Slot、CVA 和 Tailwind CSS 4。上游许可见 LICENSE.md。组件属于本仓库；更新时逐项对比上游源码，不直接覆盖业务适配。

- 编译入口：Vite Tailwind 插件；组件别名配置于 components.json 和两个 TS 配置。设计颜色复用 styles/tokens.css，从 styles/shadcn-theme.css 映射到 shadcn 语义颜色。未引入全局 Preflight；应用本身已经维护基础重置。
- 操作：Button 默认是主操作；普通操作使用 outline，次要使用 ghost，危险使用 destructive。保留原生 type/ref/disabled/aria-*；表单中非提交操作须传 type="button"。导航用 Button asChild 包装单个 Link，不嵌套交互元素。手机保留 44px 命中区。
- 表单：输入框、Textarea、NativeSelect、NativeCheckbox、NativeRadio 保留原生提交、浏览器选择器、ref 和事件。受控搜索使用 shared/ui 的 ImeInput，避免中文未选字时刷新 URL。
- 展示：使用 Status（Badge + 原有状态语义）、ActionNotice（Alert）、Card；不把操作中当库存状态，也不要为已有标题增加说明或卡片包装。
- 弹层：使用 shared/ui 的 Dialog、MoreMenu、useConfirm。原生 dialog 的顶层、草稿保护、手机安全区和还原焦点仍由现有适配层负责；关闭、确认、返回和菜单项均使用同一 Button，不为风格迁移重写表单/任务状态机。
- 验收：用真实浏览器跑合成任务，验证待办/确认/状态反馈/详情返回、真实命中面积、键盘焦点与未迁移页面。不能以“看到新组件”等同于业务动作成功。前端迁移不授权调用 115 或修改生产数据。

来源：https://ui.shadcn.com/docs/installation/vite ，https://ui.shadcn.com/r/styles/new-york-v4/button.json 及同系列 badge/input/textarea/native-select。
