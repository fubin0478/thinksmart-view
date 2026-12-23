# 窗景主题的底图 · 出处和许可

2026-12-24 Claude r117：「窗景」主题的 24 种底图，由画报主题的天气照片（`../wx/`，原图来自
[Wikimedia Commons](https://commons.wikimedia.org/) 的「精选图片」）改成。许可是 CC BY 或 CC BY-SA：可以修改、再发布，
但要写明作者和许可，并说明改了什么。

- **改了什么**：每张裁成横屏 1280×800 和竖屏 800×1280 两张；整张压暗（深色，配白字）或提亮（浅色，配深字），部分调了冷暖和饱和度；
  平滑的地方去掉了细颗粒，写字的地方和放卡片的下半截做了虚化。`-g` 是虚化后混了底色的一份，当作磨砂玻璃；`q-` 是更虚的一份，内容多的页面用。
  再存成无损 WebP（有损的在暗处看得出一格一格的方块），去掉了 EXIF 和色彩配置文件。
- **许可**：由 CC BY-SA 照片改成的文件同样按原来的 CC BY-SA 许可发布，由 CC BY 照片改成的按原来的 CC BY 许可发布。它们不受仓库代码许可的约束。
  音乐、服务器、AI 讲题、开机这几页把其中几张直接写在自己的网页里（`mist`、`town`、`snow`、`dawn`、`lsnow`、`lpartly`、`lcloudy`），主题商店的四张效果图
  （`admin/web/theme-vista-*.webp`，说明书的 `docs/images/theme-store-*.webp` 里也有小图）里有 `town`、`dusk`、`ldawn`、`lsunny`，许可和署名同上。
- **署名**：大屏主页左侧写着当前照片的地方、作者和许可；完整出处就是下面这张表。
- `num.ttf`、`num-t.ttf` 是这个项目自己画的细体数字，跟随仓库代码的许可。

| 底图 | 用在主页（天气·时段） | 地方 | 原图（Commons 页面） | 作者 | 许可 |
|---|---|---|---|---|---|
| `dawn` | 深色：晴·清晨；少云·清晨 | 新西兰 · 西尔维斯特湖 | [Lake Sylvester during the sunrise, Kahurangi, New Zealand.jpg](https://commons.wikimedia.org/wiki/File:Lake_Sylvester_during_the_sunrise,_Kahurangi,_New_Zealand.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `night` | 深色：晴·夜里；少云·夜里 | 新西兰 · 西尔维斯特湖 | [Lake Sylvester during the sunrise, Kahurangi, New Zealand.jpg](https://commons.wikimedia.org/wiki/File:Lake_Sylvester_during_the_sunrise,_Kahurangi,_New_Zealand.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `ldawn` | 浅色：晴·清晨；少云·清晨 | 新西兰 · 西尔维斯特湖 | [Lake Sylvester during the sunrise, Kahurangi, New Zealand.jpg](https://commons.wikimedia.org/wiki/File:Lake_Sylvester_during_the_sunrise,_Kahurangi,_New_Zealand.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `sunny` | 深色：晴·白天 | 瑞士 · 圣莫里茨湖 | [Sankt Moritz Lake Piz Muragl.jpg](https://commons.wikimedia.org/wiki/File:Sankt_Moritz_Lake_Piz_Muragl.jpg) | Isiwal | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lsunny` | 浅色：晴·白天、夜里 | 瑞士 · 圣莫里茨湖 | [Sankt Moritz Lake Piz Muragl.jpg](https://commons.wikimedia.org/wiki/File:Sankt_Moritz_Lake_Piz_Muragl.jpg) | Isiwal | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `dusk` | 深色：晴·傍晚 | 冰岛 · 杰古沙龙冰河湖 | [Jokulsarlon lake, Iceland.jpg](https://commons.wikimedia.org/wiki/File:Jokulsarlon_lake,_Iceland.jpg) | Kenny Muir | [CC BY 2.0](https://creativecommons.org/licenses/by/2.0/) |
| `partly` | 深色：少云·白天、傍晚 | 尼泊尔 · 朗塘的日落 | [Sunset in the Himalayas.jpg](https://commons.wikimedia.org/wiki/File:Sunset_in_the_Himalayas.jpg) | Sergey Pesterev | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lpartly` | 浅色：晴·傍晚；少云·白天、傍晚、夜里 | 尼泊尔 · 朗塘的日落 | [Sunset in the Himalayas.jpg](https://commons.wikimedia.org/wiki/File:Sunset_in_the_Himalayas.jpg) | Sergey Pesterev | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `cloudy` | 深色：阴·白天；雾·白天 | 波兰 · 雨后的贝斯基德山 | [Żywiec Beskids after rain 04.jpg](https://commons.wikimedia.org/wiki/File:%C5%BBywiec_Beskids_after_rain_04.jpg) | Pudelek | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `wet` | 深色：阴·夜里；雨·夜里 | 波兰 · 雨后的贝斯基德山 | [Żywiec Beskids after rain 04.jpg](https://commons.wikimedia.org/wiki/File:%C5%BBywiec_Beskids_after_rain_04.jpg) | Pudelek | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `gold` | 深色：阴·清晨、傍晚 | 加拿大 · 暴风雨前的艾萨克湖 | [Isaac Lake during golden hour, moments before a storm (DSCF2631).jpg](https://commons.wikimedia.org/wiki/File:Isaac_Lake_during_golden_hour,_moments_before_a_storm_(DSCF2631).jpg) | Trougnouf | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| `rain` | 深色：雨·清晨、白天、傍晚 | 苏格兰 · 雨中的拉斯丘陵 | [Rain over Beinn Eich, Luss Hills, Scotland.jpg](https://commons.wikimedia.org/wiki/File:Rain_over_Beinn_Eich,_Luss_Hills,_Scotland.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lrain` | 浅色：雨·全天；雷雨·全天 | 苏格兰 · 雨中的拉斯丘陵 | [Rain over Beinn Eich, Luss Hills, Scotland.jpg](https://commons.wikimedia.org/wiki/File:Rain_over_Beinn_Eich,_Luss_Hills,_Scotland.jpg) | Michal Klajban | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `storm` | 深色：雷雨·清晨、白天 | 老挝 · 万荣的雨季 | [Sunlight and stormy sky over the mountains and paddy fields in Vang Vieng, Laos.jpg](https://commons.wikimedia.org/wiki/File:Sunlight_and_stormy_sky_over_the_mountains_and_paddy_fields_in_Vang_Vieng,_Laos.jpg) | Basile Morin | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `bolt` | 深色：雷雨·傍晚、夜里 | 突尼斯 · 加利特岛的闪电 | [Coup de foudre et bateaux amarrées aux cotes de la Galite.jpg](https://commons.wikimedia.org/wiki/File:Coup_de_foudre_et_bateaux_amarr%C3%A9es_aux_cotes_de_la_Galite.jpg) | Atef Ouni | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `peak` | 深色：雪·清晨、傍晚 | 意大利 · 马尔莫拉达峰 | [Marmolada Sunset.jpg](https://commons.wikimedia.org/wiki/File:Marmolada_Sunset.jpg) | Dmitry A. Mottl | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) |
| `snow` | 深色：雪·白天 | 俄罗斯 · 冬天的塔加奈山 | [Зимний Таганай.jpg](https://commons.wikimedia.org/wiki/File:%D0%97%D0%B8%D0%BC%D0%BD%D0%B8%D0%B9_%D0%A2%D0%B0%D0%B3%D0%B0%D0%BD%D0%B0%D0%B9.jpg) | Евгений774 | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lsnow` | 浅色：雪·白天、夜里 | 俄罗斯 · 冬天的塔加奈山 | [Зимний Таганай.jpg](https://commons.wikimedia.org/wiki/File:%D0%97%D0%B8%D0%BC%D0%BD%D0%B8%D0%B9_%D0%A2%D0%B0%D0%B3%D0%B0%D0%BD%D0%B0%D0%B9.jpg) | Евгений774 | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lwinter` | 浅色：雪·清晨、傍晚 | 德国 · 雪中的特鲁帕赫河谷 | [Truppachtal Erlen Schnee-20190204-RM-173136.jpg](https://commons.wikimedia.org/wiki/File:Truppachtal_Erlen_Schnee-20190204-RM-173136.jpg) | Ermell | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `town` | 深色：雪·夜里 | 瑞士 · 楚格老城的雪夜 | [CH.ZG.Zug View from Guggi 01 16x9+R 8192x4608 Br058 gp denoising Br075.jpg](https://commons.wikimedia.org/wiki/File:CH.ZG.Zug_View_from_Guggi_01_16x9%2BR_8192x4608_Br058_gp_denoising_Br075.jpg) | Roy Egloff | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `lfog` | 浅色：雾·清晨、傍晚、夜里 | 爱沙尼亚 · 卡凯尔达亚沼泽 | [Hommikune udu Kakerdaja rabas.jpg](https://commons.wikimedia.org/wiki/File:Hommikune_udu_Kakerdaja_rabas.jpg) | Abrget47j | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) |
| `lcloudy` | 浅色：阴·全天；雾·白天 | 乌克兰 · 锡涅维尔国家公园 | [21-224-5054 NNP Synevyr RB 18.jpg](https://commons.wikimedia.org/wiki/File:21-224-5054_NNP_Synevyr_RB_18.jpg) | Rbrechko | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| `sea` | 深色：雾·清晨、傍晚 | 法国 · 孚日山区的云海 | [Vallee-brouillard.jpg](https://commons.wikimedia.org/wiki/File:Vallee-brouillard.jpg) | Thomas Bresson | [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/) |
| `mist` | 深色：雾·夜里 | 法国 · 孚日山区的云海 | [Vallee-brouillard.jpg](https://commons.wikimedia.org/wiki/File:Vallee-brouillard.jpg) | Thomas Bresson | [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/) |
