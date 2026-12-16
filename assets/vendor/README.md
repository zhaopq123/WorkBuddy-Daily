# 前端依赖（本地副本）

看板页面不依赖外部 CDN，以下依赖按原样保存在本目录，均为 MIT 许可：

| 文件 | 项目 | 版本 | 许可证 | 来源 |
| --- | --- | --- | --- | --- |
| `vue.global.prod.js` | [Vue.js](https://vuejs.org/) | 3.5.13 | MIT | https://unpkg.com/vue@3.5.13/dist/vue.global.prod.js |
| `element-plus.full.min.js`、`element-plus.css`、`element-plus-dark.css`、`element-plus-locale-zh-cn.min.js` | [Element Plus](https://element-plus.org/) | 2.9.3 | MIT | https://unpkg.com/element-plus@2.9.3/ |
| `chart.umd.js` | [Chart.js](https://www.chartjs.org/) | 4.4.7 | MIT | https://unpkg.com/chart.js@4.4.7/dist/chart.umd.js |

升级步骤：从对应版本链接重新下载同名文件覆盖即可，再检查 `dashboard.html` 中的引用与页面是否正常。
