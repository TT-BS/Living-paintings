# 嵌入与生命周期

`bundle`产生自包含`out/index.html`和需HTTP服务的`out/site/`。工作原图为无损`picture.png`，`scene.original`引用它；图层编码是否无损在assetContract中记录。原图回退与图层合成各自验证。

## 手动挂载

```html
<div id="art" style="position:relative">
  <img src="art/picture.png" alt="画面说明" style="display:block;width:100%;height:auto">
</div>
<script src="art/living-picture.js"></script>
<script>
fetch('art/scene.json').then(r => {
  if (!r.ok) throw new Error('Scene unavailable');
  return r.json();
}).then(scene => {
  const picture = LivingPicture.mount('#art', scene, {base:'art/'});
  picture.ready.catch(error => console.warn(error));
});
</script>
```

也可以不写脚本：容器加`data-living-picture="art/scene.json"`，页面只引用`hooks.js`（若有）和`living-picture.js`，播放器自行读取并挂载；`site/index.html`就是这样写的。网站的Content-Security-Policy禁止内联脚本时用这种方式，只需`script-src`、`connect-src`、`img-src`允许这些文件所在的源。素材放在别的域名时，该域名要返回`Access-Control-Allow-Origin`，否则WebGL不能读图层，画面停在原图。

若scene引用hooksId，先加载bundle生成的hooks.js，再挂载。自包含页已经处理hooks与assets，不要重复执行第二次挂载。组件离开时调用`LivingPicture.unmount(element)`；它也取消尚未完成的autoMount请求。手动fetch的取消由组件负责，已卸载组件不能再mount。

## 状态约定

- pause/reset恢复工作原图并复位；play从明确的初始状态继续。seek/advance/snapshot是确定性验证接口，不代表用户暂停。
- 初始减少动态不加载动画层、不建立GL；原图正常解码。运行中偏好切换取消等待并释放图形资源。媒体恢复、context恢复和迟到请求都受实例生命周期约束。
- 隐藏或离屏停止实时绘制，保留当前状态；这不同于用户暂停回原图，也不表示初始离屏挂载零加载。
- 页面用`visibility:hidden`或`display:none`藏起原图（轮播的一页、只给宽屏看的图，写在图上或外层都算），画布和按钮一起藏起并停止绘制，也可以把图形上下文让给别的画；原图再出现时先是原图，约0.25秒内从头开始动。播放时每帧顺带看一次；没有绘制时，`display`的变化由ResizeObserver告知，`visibility`只在画已被藏起、或暂停且有按钮时每0.25秒看一次（安静段里不看，按钮到段末才跟着藏起）。例外：挂载时就写着`display:none`、从未显示过的原图只当素材来源，画布照常铺满容器。
- 减少动态、WebGL不可用、着色器或图层加载失败、图形上下文丢失时显示原图，暂停按钮随之隐藏。`ready`在失败时拒绝；不处理它也不会再报一次未捕获错误，失败由`onError`或控制台警告报告。加载失败后可再调`play()`重试。
- 打印时换成原图（WebGL画布打印出来是空白），打印后继续。
- 触摸不拦截页面滚动。手指按下后在原处抬起才算点画，滚动经过不算；鼠标按左键即算。
- 浏览器同时只保留有限个WebGL上下文（桌面约16个，Android约8个），超出就丢掉最早的，哪怕它正在屏幕上。所以同页已有6个在用时，离屏最久的画先交出上下文，只留原图和解码后的素材，回到视口附近停留约0.15秒后再重建（快速滚过的不重建，只显示原图），并从头开始：起始帧就是原画，所以从静止到动没有跳变。这样的画`ready`照常完成；`seek`会立即重建它。6幅以内的页面不受影响。横向排列的画同样只算屏幕附近的那几幅。正在屏幕上的画若被浏览器收走上下文，先显示原图，约1秒后浏览器没有归还就换一块新画布重新建立；前提是有余量（在用不到6个，或有离屏的画可以交出），否则一直显示原图，等别的画离开屏幕再补上。同一次停留最多补3次，以免与页面里别的WebGL内容来回争抢。所以同屏多于浏览器上限（桌面约16幅）时，多出的几幅只有原图。
- 卸载时立即释放上下文、监听和定时器，并撤去播放器给容器加的`position`、`isolation`与`aspect-ratio`，以及给裁切内容的包裹层加的`position`。原图留在原处，容器里原本没有`<img>`、由播放器补上的那张也一样；同一容器再挂载别的画时，补上的那张换成新画的原图。自己提供`<canvas>`作挂载目标时，上下文归页面所有，播放器不释放它。
- 安静段的停算与唤醒遵守[runtime-rest-contract.md](runtime-rest-contract.md)；只有工具实际支持的场景声明可用，不能把任意低速运动判作静止。
- 透明动画显示canvas时隐藏底下原图，避免重复alpha覆盖；回退时恢复原图。隐藏的做法是用`object-position`把画面移出原图自己的框：`<img>`仍在页面里，读屏软件照常读到`alt`，边框和阴影也不消失。播放期间行内的`object-position`和`transition-property`由播放器管理，不要另改；页面写的`transition`照常生效，只是不包括`object-position`。第三方页面不要另加第二份动态叠层。
- canvas放在原图旁边，正好盖住原图的内容框，而不是整个容器：图注、内边距、居中、`object-fit`与`object-position`、圆角、`filter`、`transform`（含`scale`、`rotate`、`translate`）、`opacity`、`mix-blend-mode`、`clip-path`、`mask`和层叠顺序都逐帧跟随原图，悬停放大、淡入、深色模式调暗都照常；画布不接收指针事件，指针碰到的始终是原图：`img:hover`、图上的点击事件（如点开大图）、包在图外的链接和右键菜单照常，点画的反应也照常；叠在图上的标题仍在上面，用同一个网格单元或负外边距叠上去、没有定位的文字也一样，写在`<img>`前面的角标和容器`::before`铺的罩色也一样（原图带背景色、或图外还有`<picture>`、链接等包裹层时除外：给文字加`position:relative`，给角标或罩色加`z-index:1`）。图外的包裹层若裁切内容（圆角、横向滚动），画布一同被裁切和滚动。为了让未定位的文字和`::before`留在画上面，播放器会给容器加`isolation:isolate`，不需要时不加；加了以后，容器里的`z-index`只在容器内比较：伸出容器的菜单可能被后面的卡片盖住，容器内`z-index:-1`的装饰会露在容器自己的背景上面。介意时给罩色加`z-index:1`、给文字加`position:relative`，就不必加`isolation`。播放器解决不了的：容器外面、写在画之前、有定位而没有`z-index`的元素（吸顶或绝对定位的页眉），原本盖住图，挂载后会被画盖住，请给它`z-index:1`。暂停按钮放在画面右下角，不在容器的角上；挂载目标可以是行内的`<a>`、`<span>`，图也可以在表格里。`srcset`或`<picture>`换成另一种长宽比的裁切时，动画按`cover`裁切，不会压扁，但裁切位置未必与那张图相同。原图有边框或内边距时，`clip-path`和`mask`按去掉边框后的框计算，会有出入，需要时加在容器上。
- 播放期间容器里多出一个canvas和一个按钮（都是绝对定位）。页面样式常按相邻或首尾元素写（`img + figcaption`、`:last-child`、`> * + *`、Tailwind的`space-y-*`），所以挂载时逐个试放：canvas先试原图后面，再试前面和末尾；按钮先试末尾，再试画的旁边；取第一个不改变原图和相邻元素样式与位置的地方。给所有`canvas`、`button`或容器子元素写的外边距、边框、尺寸限制对它们无效（`!important`除外）。仍可能受影响的：每个位置都会碰到某条规则时，按第一个位置放；只在某些屏宽下生效的相邻规则，只按挂载时的样子判断；`:nth-child`对较远的元素不逐一检查。遇到时把`<img>`单独包一层作挂载目标，图注放在外面。

## 加载体积

- 打包时用`bundle --format lossless`：每层取PNG与无损WebP中较小者，解码像素相同；示例图连同原图回退从91 KB降到60 KB，笔触细密的画省得少。WebP需Safari 14以上。
- 服务器对`.js`、`.json`开启gzip或brotli（播放器约155 KB，gzip后约50 KB）；图片已压缩，不必再压。
- 文件名不含版本号，重新打包后名字不变。要长期缓存，就把整个`site/`放进带版本的目录（如`art-v3/`）并改`base`；否则用`Cache-Control: no-cache`让浏览器每次核对。
- 首屏的画：`<img>`先显示原图，不等脚本。脚本可加`defer`，挂载代码随之放到`DOMContentLoaded`之后。首屏以下的画，`<img>`加`loading="lazy"`，并在接近视口时才fetch场景与挂载。

## 在实际页面验收

核容器比例、布局变动、目标显示尺寸、DPR、按钮可达性、无指针时的主导动态、减少动态、暂停重播、离屏返回和快速组件切换。确认同一画面只有一个存活实例。GL或资产失败时原图仍应可读；失败不自动算动画交付完成。以画意选择的小幅或分布变化仍须在实际容器尺寸可察觉，不因桌面原生图可见就宣称手机通过。

初始原图和动画资产的网络成本分开记录。内联文件已经携带素材，不能因少调用loadImage而声称没有传输。保留实际可用的无损回退，不以压缩后的预览图替代它。
