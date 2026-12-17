/**
 * 示例插件「_template」的配置卡片
 * ================================================================
 * scan-plugins.ps1 扫描到这个文件后，config-generator.html 会把它渲染成该插件的配置表单。
 * 本文件夹是模板（下划线前缀不会被扫描），此卡片仅为示范——复制 _template/ 文件夹改名后，
 * 把 name 与 index.py 内的 NAME / DEFAULT_CONFIG 一并改成你的插件名。
 *
 *   name    必填，必须等于插件文件夹名（也就是 plugins 配置里的节名）
 *   fields  字段列表。key 是插件配置段里的顶层字段名；留空的字段不会写入配置
 *           enabled 是保留字段，由生成器的「插件启停」卡片管理，不能在这里声明
 * 卡片代码在生成器的全局作用域里执行（new Function 注入 PluginCard），只用原生 DOM API。
 */
PluginCard.define({
  name: '_template',
  title: '示例插件',
  desc: '插件的配置卡片示范。复制 _template/ 文件夹改名后使用，本体见同目录 index.py。',
  fields: [
    { key: 'accounts', label: '限定账号', type: 'lines', help: '每行一个用户名；留空 = 全部账号' },
  ],
});
