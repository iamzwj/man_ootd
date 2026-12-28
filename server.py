"""On-demand public-image discovery. Stores URLs in bounded RAM; never stores image files."""
import concurrent.futures as cf
import hashlib, html, json, os, re, threading, time, subprocess
from pathlib import Path
import mimetypes
import socket, ipaddress
import visual_filter
import personal
from html.parser import HTMLParser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse, quote
from urllib.request import Request, urlopen

TOPICS={
'outfit':{
 '简约干净':['minimal men outfit street','clean Asian menswear outfit','Korean simple men outfit','minimalist men casual outfit'],
 '日系 Cityboy':['cityboy outfit men','Japanese cityboy outfit','日系 男生 穿搭','Japanese men casual street outfit'],
 '韩系休闲':['korean men outfit','Korean boy casual outfit','韩系 男生 穿搭','Korean men summer outfit'],
 '街头潮流':['Asian men streetwear outfit','young men oversized streetwear','男生 街头 穿搭','men street style outfit'],
 '复古美式':['Asian men vintage outfit','men vintage americana outfit','男生 美式复古 穿搭','men vintage denim outfit'],
 '运动休闲':['men sporty casual outfit','Korean men track jacket outfit','男生 运动休闲 穿搭','men sportswear street outfit'],
 '轻户外':['gorpcore men outfit','Asian men outdoor outfit','男生 轻户外 穿搭','Japanese men hiking outfit']},
'photo':{
 '酒吧夜色':['man bar portrait photography','Korean boy bar aesthetic','男生 酒吧 氛围感 摄影','man cafe bar night photography'],
 '城市街拍':['man street candid photography','Korean boy street night portrait','男生 街拍 氛围感 摄影','Asian man city film photography'],
 '海边日落':['man beach portrait photography','Korean boy beach photography','男生 海边 氛围感 摄影','Asian man seaside sunset film'],
 '咖啡馆':['man cafe photography','Korean boy coffee aesthetic','男生 咖啡馆 氛围感 摄影','Asian man cafe candid portrait'],
 '公园绿地':['man park portrait photography','Korean boy park picnic','男生 公园 氛围感 摄影','Asian man forest film portrait'],
 '天台屋顶':['man rooftop portrait photography','Korean boy rooftop aesthetic','男生 天台 摄影','young man rooftop sunset portrait'],
 '室内光影':['man window light portrait','Korean boy indoor photography','男生 室内 光影 摄影','Asian man bedroom film portrait'],
 '旅行途中':['man travel candid photography','Korean boy train travel','男生 旅行 胶片 摄影','Asian man travel street photography']}}
BAD=re.compile(r'\b(?:beard|bearded|women|woman|girls?|nude|shirtless|collage|drawing|illustration|cartoon|prompt|midjourney|gemini|AI.generated|AI art|AI photo|stock photo|stock image|mature|older|haircut|hairstyle|grammar|alphabet|hangul|learning|language|recipe|wallpaper|lyrics)\b|大叔|中年|女装|女头|拼图|宫格|提示词|AI生成',re.I)
MALE=re.compile(r'\b(?:men|man|mens|male|boy|boys|menswear|cityboy|gorpcore)\b|男|メンズ|男性|남자|남성',re.I)
STYLE=re.compile(r'\b(?:outfit|outfits|streetwear|menswear|casual|cityboy|gorpcore|fashion|clothing)\b|穿搭|コーデ|스타일',re.I)
SCENES={'酒吧夜色':r'bar|night|drink|酒吧','城市街拍':r'street|urban|city|街','海边日落':r'beach|sea|ocean|summer|海','咖啡馆':r'cafe|café|coffee|咖啡','公园绿地':r'park|picnic|forest|garden|公园','天台屋顶':r'rooftop|roof|天台|屋顶','室内光影':r'window|indoor|bedroom|room|窗|室内','旅行途中':r'travel|train|journey|trip|旅行'}
POOL=cf.ThreadPoolExecutor(max_workers=8)
CACHE=OrderedDict();LOCK=threading.Lock();GATE=threading.BoundedSemaphore(2)
VISUAL_POOL=cf.ThreadPoolExecutor(max_workers=8)

def read_public(url):
 result=subprocess.run(['curl','--http1.1','--fail','--silent','--show-error','--connect-timeout','3','--max-time','5','--retry','1','--retry-delay','0','--retry-all-errors','-L','--compressed','-A','Mozilla/5.0','-H','Accept-Language: en-US,en;q=0.8,zh-CN;q=0.7',url],capture_output=True,timeout=11,check=True)
 if len(result.stdout)>4_000_000:raise ValueError('response too large')
 return result.stdout

def read_image(url):
 if (urlparse(url).hostname or '')=='hips.hearstchina.com':url=url.split('?')[0]+'?resize=500:*'
 if not public_url(url,resolve=True):raise ValueError('non-public image URL')
 result=subprocess.run(['curl','--http1.1','--fail','--silent','--show-error','--connect-timeout','2','--max-time','6','--max-filesize','4000000',quote(url,safe=':/?&=%*')],capture_output=True,timeout=7,check=True)
 if len(result.stdout)>4_000_000:raise ValueError('image too large')
 return result.stdout

def source(url):
 try:
  u=urlparse(url);h=u.hostname or ''
  if u.scheme!='https':return None
  if re.fullmatch(r'(?:[a-z]{2,3}\.)?pinterest\.(?:com|co\.uk|jp|fr|de|ca|es|it|com\.au|com\.mx)',h):return 'Pinterest' if '/pin/' in u.path else None
  for host,label in [('instagram.com','Instagram'),('xiaohongshu.com','小红书'),('wear.jp','WEAR'),('musinsa.com','MUSINSA'),('uniqlo.com','StyleHint'),('beams.co.jp','BEAMS'),('lemon8-app.com','Lemon8'),('dappei.com','Dappei')]:
   if h==host or h.endswith('.'+host):
    if label=='Instagram' and not u.path.startswith('/p/'):return None
    if label=='MUSINSA' and not u.path.startswith('/snap/'):return None
    if label=='StyleHint' and 'styling' not in u.path:return None
    if label=='BEAMS' and '/styling/' not in u.path:return None
    if label=='WEAR' and not re.search(r'/\d+/$',u.path):return None
    return label
 except ValueError:pass
 return None

def identity(url):
 u=urlparse(url);p=u.path
 if (u.hostname or '').endswith('pinimg.com'):
  m=re.search(r'/([a-f0-9]{32})\.',p)
  if m:return m[1]
 return hashlib.sha256((u.netloc+p).encode()).hexdigest()[:32]

def parse_images(text,channel,category):
 found={}
 for raw in re.findall(r'\bm="([^"]+)"',text):
  try:d=json.loads(html.unescape(raw))
  except (ValueError,TypeError):continue
  title=html.unescape(d.get('t') or d.get('desc') or '').replace('\ue000','').replace('\ue001','')
  page=d.get('purl','');image=d.get('murl','');label=source(page)
  if not label or not image.startswith('https://') or BAD.search(title) or not MALE.search(title):continue
  if channel=='outfit' and not STYLE.search(title):continue
  if channel=='photo' and not re.search(SCENES[category],title,re.I):continue
  # Prefer individual photographs, not broad boards, shopping pages, or video.
  if re.search(r'/reel/|/video/|/ideas/',page):continue
  uid=identity(image);thumb=d.get('turl','')
  if not re.match(r'^https://(?:tse?\d|ts\d)\.mm\.bing\.net/',thumb):thumb=''
  found[uid]={'id':uid,'imageKey':uid,'image':image,'originalImage':image,'thumbnail':thumb,'url':page,'source':label,'originalTitle':title[:350],'title':category+' · '+('日常搭配' if channel=='outfit' else '生活摄影'),'channel':channel,'category':category,'tags':[],'collectedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
 return list(found.values())

def plan(channel,category,cursor):
 cats=list(TOPICS[channel]) if category=='全部' else [category]
 jobs=[]
 for k in range(2):
  n=cursor*2+k;cat=cats[n%len(cats)];variant=(n//len(cats))%4;page=cursor//2
  jobs.append((channel,cat,TOPICS[channel][cat][variant],page))
 return jobs

DUITANG_QUERIES={
'简约干净':['男生简约穿搭','男生日常穿搭','男生干净穿搭','简约男装'],
'日系 Cityboy':['日系男生穿搭','cityboy男生','日系男装','日系穿搭男'],
'韩系休闲':['韩系男生穿搭','韩国男生穿搭','韩系男装','男生休闲穿搭'],
'街头潮流':['男生街头穿搭','男生潮流穿搭','街头男装','男生宽松穿搭'],
'复古美式':['男生复古穿搭','美式复古男生','阿美咔叽男','男生牛仔穿搭'],
'运动休闲':['男生运动穿搭','男生运动休闲','男生卫衣穿搭','运动风男生'],
'轻户外':['男生户外穿搭','山系穿搭男','男生冲锋衣穿搭','机能风男生'],
'酒吧夜色':['男生酒吧拍照','男生夜晚氛围感','男生酒吧','男生夜景摄影'],
'城市街拍':['男生街拍氛围感','男生街头摄影','男生夜景街拍','男生街拍'],
'海边日落':['男生海边氛围感','男生海边摄影','男生海边日落','男生海边'],
'咖啡馆':['男生咖啡馆拍照','男生咖啡店氛围感','男生咖啡馆','男生咖啡店'],
'公园绿地':['男生公园拍照','男生草地摄影','男生树林氛围感','男生公园'],
'天台屋顶':['男生天台拍照','男生天台氛围感','男生屋顶摄影','男生天台'],
'室内光影':['男生室内光影','男生窗边摄影','男生室内氛围感','男生房间摄影'],
'旅行途中':['男生旅行摄影','男生旅行氛围感','男生车窗摄影','男生旅行拍照']}
# Search relevance is not evidence of the subject. Unknown captions fail closed.
EXCLUDE_SUBJECT=re.compile(r'女|卡通|动漫|动画|漫画|二次元|插画|手绘|绘画|绘本|同人|乙游|游戏|建模|渲染|虚拟|纸片|男头|头像|情侣|情头|壁纸|表情包|Q版|正太|少年感插图|(?<![A-Za-z])AI(?![A-Za-z])|大胡子|胡须|胡子|老年|大叔|中年|beard|anime|cartoon|illustration|drawing|render|female|woman|women|girl|avatar',re.I)
REAL_PHOTO=re.compile(r'真人|实拍|摄影|写真|街拍|自拍|胶片|拍照|拍摄|生活照|日常照|人像|photograph|portrait|street.?snap|real.?photo',re.I)
PERSON_MALE=re.compile(r'男生|男士|男性|男孩|男模|男装|男友|男人|menswear|\b(?:men|man|male|boy)\b',re.I)
def eligible_person(row,channel,category):
 caption=str(row.get('msg') or '')
 album=row.get('album') or {}
 tags=row.get('tags') or []
 text=caption+' '+json.dumps(tags,ensure_ascii=False)+' '+str(album.get('name',''))
 if BAD.search(text) or EXCLUDE_SUBJECT.search(text):return False
 # Require affirmative male and real-photography evidence from the original post,
 # never from our search query or a generated category label.
 if not PERSON_MALE.search(caption) and not visual_filter.ready():return False
 if not REAL_PHOTO.search(text) and not visual_filter.ready():return False
 if channel=='outfit' and not STYLE.search(caption):return False
 if channel=='photo' and not re.search(SCENES[category],text,re.I):return False
 return True

def count_value(row,key):
 value=row.get(key)
 if isinstance(value,bool):return None
 try:
  n=int(value)
  return n if n>=0 else None
 except (TypeError,ValueError,OverflowError):return None

def engagement(row):
 return {'likes':count_value(row,'like_count'),'favorites':count_value(row,'favorite_count'),'views':count_value(row,'view_count')}

def heat_value(item):
 m=item.get('engagement') or {}
 return max(m.get('likes') or 0,m.get('favorites') or 0,(m.get('views') or 0)/100)

def has_heat(item):
 return heat_value(item)>=100 or bool(item.get('ranking'))

def duitang(job,cursor):
 ch,cat,_,page=job
 # The cursor advances query variants and the provider's genuine start offset.
 # Query and page are already determined by the shared pagination plan.
 variant=TOPICS[ch][cat].index(job[2])
 search=DUITANG_QUERIES[cat][variant]
 params=urlencode({'kw':search,'type':'feed','start':page*36,'limit':36,'include_fields':'like_count,favorite_count,source_link'},quote_via=quote)
 url='https://www.duitang.com/napi/blog/list/by_search/?'+params
 cachekey=('duitang-engagement',cat,variant,page)
 with LOCK:
  hit=CACHE.get(cachekey)
  if hit and time.monotonic()-hit[0]<120:return hit[1],True
 try:
  raw=json.loads(read_public(url))
  if raw.get('status')!=1:return [],False
  rows=raw.get('data',{}).get('object_list',[]);result=[]
  for row in rows:
   p=row.get('photo') or {};image=p.get('path','');msg=row.get('msg','');w=p.get('width',0);h=p.get('height',0)
   if row.get('short_video') or row.get('buyable') or p.get('aigc_label',-1)>0 or not eligible_person(row,ch,cat):continue
   if not image.startswith('https://') or not re.fullmatch(r'(?:[a-z0-9-]+\.)*(?:dtstatic\.com|duitang\.com)',urlparse(image).hostname or ''):continue
   if not w or not h or min(w,h)<280 or w/h>1.7 or w/h<.48:continue
   uid=identity(image);result.append({'id':uid,'imageKey':uid,'image':image,'originalImage':image,'url':'https://www.duitang.com/blog/?id='+str(row['id']),'source':'堆糖','engagement':engagement(row),'originalTitle':msg[:350],'title':cat+' · '+('日常搭配' if ch=='outfit' else '生活摄影'),'channel':ch,'category':cat,'tags':[],'width':w,'height':h,'collectedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())})
  if visual_filter.ready():
   result=screen_photography(sorted(result,key=heat_value,reverse=True)[:12])
  with LOCK:
   CACHE[cachekey]=(time.monotonic(),result);CACHE.move_to_end(cachekey)
   while len(CACHE)>128:CACHE.popitem(last=False)
  return result,True
 except Exception:return [],False

# Public domestic sources. Topic snapshots are finite; never invent pagination.
PROVIDERS = ['堆糖', '图虫', '得物']
OUTFIT_PATTERNS = {
 '日系 Cityboy': r'日系|cityboy', '韩系休闲': r'韩系|韩国',
 '复古美式': r'复古|美式|阿美咔叽', '运动休闲': r'运动|卫衣|球衣',
 '轻户外': r'户外|山系|冲锋衣|机能', '街头潮流': r'街头|潮流|痞帅',
 '简约干净': r'简约|干净|基础款|极简|日常穿搭|休闲穿搭|男生穿搭|男士穿搭'}
DEWU_TOPICS = (2725304, 3553172, 3250259, 1343)


def public_cached(key, fetch):
 with LOCK:
  hit=CACHE.get(key)
  if hit and time.monotonic()-hit[0]<120:return hit[1],True
 try:
  rows=fetch()
  with LOCK:
   CACHE[key]=(time.monotonic(),rows);CACHE.move_to_end(key)
   while len(CACHE)>128:CACHE.popitem(last=False)
  return rows,True
 except Exception:return [],False


def classify_caption(text, channel):
 patterns=OUTFIT_PATTERNS if channel=='outfit' else SCENES
 return next((cat for cat,pattern in patterns.items() if re.search(pattern,text,re.I)),None)


def domestic_item(image, page, label, caption, tags, channel, category, width, height, metrics):
 # All new sources require the existing visual model. Missing model fails closed.
 if not visual_filter.ready() or BAD.search(caption) or EXCLUDE_SUBJECT.search(caption):return None
 if not MALE.search(caption+' '+' '.join(tags)):return None
 if channel=='outfit' and not STYLE.search(caption+' '+' '.join(tags)):return None
 cat=classify_caption(caption+' '+' '.join(tags),channel)
 if not cat or category!='全部' and cat!=category:return None
 if not isinstance(width,int) or not isinstance(height,int) or min(width,height)<280 or not .48<=width/height<=1.7:return None
 u=urlparse(image)
 hosts={'图虫':('photo.tuchong.com',),'得物':('image-cdn.poizon.com','image-cdn.dewu.com','cdn.poizon.com','qiniu.dewucdn.com')}
 if u.scheme!='https' or u.hostname not in hosts[label]:return None
 uid=identity(image)
 return {'id':uid,'imageKey':uid,'image':image,'originalImage':image,'url':page,'source':label,
  'originalTitle':caption[:1000],'title':cat+' · '+('日常搭配' if channel=='outfit' else '生活摄影'),
  'channel':channel,'category':cat,'tags':tags,'width':width,'height':height,'engagement':metrics,
  'collectedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}


def screen_domestic(rows):
 return screen_photography(sorted(rows,key=heat_value,reverse=True)[:12])


def tuchong(channel,category,cursor):
 def fetch():
  # Search original posts, retaining provider page numbers and post URLs.
  query=['男生人像','男生写真','男士摄影','男人肖像','男生胶片'][cursor%5]
  params=urlencode({'query':query,'page':cursor//5+1,'count':20})
  data=json.loads(read_public('https://tuchong.com/rest/search/posts?'+params))
  posts=data.get('data',{}).get('post_list')
  if data.get('result')!='SUCCESS' or not isinstance(posts,list):raise ValueError('invalid tuchong response')
  result=[]
  for row in posts:
   if row.get('type')!='multi-photo' or row.get('delete'):continue
   page=row.get('url','');u=urlparse(page)
   if u.scheme!='https' or not re.fullmatch(r'(?:[a-z0-9-]+\.)?tuchong\.com',u.hostname or '') or not re.fullmatch(r'/\d+/\d+/',u.path):continue
   tags=[str(t.get('tag_name','')) for t in row.get('tags',[]) if not EXCLUDE_SUBJECT.search(str(t.get('tag_name','')))]
   # Use tag names only; group descriptions are not evidence about this photograph.
   caption=html.unescape(re.sub('<[^>]+>',' ',str(row.get('title',''))+' '+str(row.get('content',''))+' '+str(row.get('excerpt',''))))
   metrics={'likes':count_value(row,'favorites'),'favorites':count_value(row,'collect_num'),'views':count_value(row,'views')}
   for photo in row.get('images',[])[:3]:
    uid=str(photo.get('user_id',''));iid=str(photo.get('img_id_str') or photo.get('img_id',''))
    if not uid.isdigit() or not iid.isdigit():continue
    item=domestic_item('https://photo.tuchong.com/'+uid+'/lr/'+iid+'.jpg',page,'图虫',caption,tags,channel,category,photo.get('width'),photo.get('height'),metrics)
    if item:result.append(item)
  return screen_domestic(result)
 return public_cached(('tuchong',channel,category,cursor),fetch)


TUCHONG_PORTRAIT_TAGS=('男生写真','男生人像','谁说图虫没有男生写真','你拍过的男生','男生胶片','男模','日系男生','男生街拍','男生咖啡馆','黑白男像')


def tuchong_tag_photos(cursor):
 tag=TUCHONG_PORTRAIT_TAGS[cursor%len(TUCHONG_PORTRAIT_TAGS)]
 page=cursor//len(TUCHONG_PORTRAIT_TAGS)+1

 def fetch():
  query=urlencode({'page':page,'count':20,'order':'new'})
  data=json.loads(read_public('https://tuchong.com/rest/tags/'+quote(tag,safe='')+'/posts?'+query))
  posts=data.get('postList')
  if data.get('result')!='SUCCESS' or not isinstance(posts,list):
   raise ValueError('invalid tuchong tag response')

  series=[]
  for post in posts:
   if post.get('type')!='multi-photo' or post.get('delete'):
    continue
   original=post.get('url','')
   if not re.fullmatch(r'https://tuchong\.com/\d+/\d+/',original):
    continue
   caption=html.unescape(re.sub(r'<[^>]+>',' ',str(post.get('title') or '')+' '+str(post.get('excerpt') or '')))
   if BAD.search(caption) or EXCLUDE_SUBJECT.search(caption):
    continue
   tags=[str(t.get('tag_name','')) for t in post.get('tags',[])]
   category=classify_caption(caption+' '+' '.join(tags),'photo') or '电影人像'
   images=[]
   for photo in post.get('images',[])[:6]:
    owner=str(photo.get('user_id',''))
    image_id=str(photo.get('img_id_str') or photo.get('img_id',''))
    if not owner.isascii() or not owner.isdigit() or not image_id.isascii() or not image_id.isdigit():
     continue
    image='https://photo.tuchong.com/'+owner+'/lr/'+image_id+'.jpg'
    item=photography_item(image,original,caption,category,'图虫公开标签',photo.get('width'),photo.get('height'))
    if item:
     images.append(item)
   if images:
    series.append(images)

  # Give each original post a chance before screening more photos from the same shoot.
  candidates=[images[index] for index in range(6) for images in series if index<len(images)]
  return screen_photography(candidates)

 return public_cached(('tuchong-portrait-tag',tag,page),fetch)


def dewu(channel,category,cursor):
 # Public SSR topic pages ignore lastId. Each topic is requested once per stream.
 if channel!='outfit' or cursor>=len(DEWU_TOPICS):return [],True
 def fetch():
  text=read_public('https://m.dewu.com/h5-sociality/h5community/dongtai?tagId='+str(DEWU_TOPICS[cursor])).decode('utf-8')
  match=re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',text,re.S)
  if not match:raise ValueError('dewu visitor page')
  response=json.loads(match[1])['props']['pageProps']['getData']
  if response.get('status')!=200:raise ValueError('dewu unavailable')
  data=response['data']
  if not isinstance(data.get('hotList'),list):raise ValueError('invalid dewu response')
  result=[]
  for row in data['hotList']:
   feed=row.get('feed',{});content=feed.get('content',{});post_id=str(content.get('contentId',''))
   if content.get('contentType')!=0 or not post_id.isdigit():continue
   caption=str(content.get('title') or '')+' '+str(content.get('content') or '')
   tags=[str(t.get('tagName','')) for t in content.get('label',{}).get('tags',[])]
   counter=feed.get('counter',{})
   metrics={'likes':count_value(counter,'lightNum'),'favorites':count_value(counter,'collectNum'),'views':count_value(counter,'readNum')}
   # Exact share route used by the provider's own public page.
   page='https://m.dewu.com/rn-activity/community-share?trendId='+post_id
   for photo in content.get('media',{}).get('list',[])[:3]:
    if photo.get('mediaType')!='img':continue
    item=domestic_item(photo.get('url',''),page,'得物',caption,tags,channel,category,photo.get('width'),photo.get('height'),metrics)
    if item:result.append(item)
  return screen_domestic(result)
 return public_cached(('dewu',channel,category,cursor),fetch)

PHOTO_QUERIES = {
 '电影人像': ['cinematic male portrait photography', 'moody man portrait natural light', 'editorial male portrait film photography', '男生 电影感 氛围感 人像 摄影'],
 '黑白情绪': ['black and white man portrait photography', 'male monochrome cinematic portrait', '男生 黑白 情绪 写真'],
 **TOPICS['photo']}
REVIEW_POLICY='domestic-clothed-v6'
PROVIDERS = ['360 图片', '摄影社区搜索', '堆糖', '图虫', '图虫公开标签', 'ELLEMEN公开作品']
DOMESTIC_DOMAINS=('douyin.com','xiaohongshu.com','weibo.com','weibo.cn','zcool.com.cn','tuchong.com','poco.cn','mipai.com.cn','duitang.com','lofter.com','huaban.com','douban.com','zhihu.com','ellemen.com','ellemen.com.cn','hearst.com.cn','gq.com.cn','vogue.com.cn','bazaarchina.com','sohu.com','sina.com.cn','sina.cn','baidu.com','163.com','qq.com')
def domestic_source(url):
 try:
  host=(urlparse(url).hostname or '').lower()
  return any(host==d or host.endswith('.'+d) for d in DOMESTIC_DOMAINS)
 except ValueError:return False


def public_url(url, resolve=False):
 try:
  u=urlparse(url);host=u.hostname or ''
  if u.scheme!='https' or u.username or u.password or not host or u.port not in (None,443):return False
  if host=='localhost' or '.' not in host or host.endswith(('.local','.internal','.localhost')):return False
  try:
   if not ipaddress.ip_address(host).is_global:return False
  except ValueError:pass
  if resolve:
   addresses=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
   if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):return False
  return True
 except (ValueError,OSError):return False


def photo_plan(category,cursor):
 cats=list(PHOTO_QUERIES) if category=='全部' else [category]
 cat=cats[cursor%len(cats)]
 # Every full pass advances a real provider page; variants change between passes.
 cycle=cursor//len(cats);variants=PHOTO_QUERIES[cat]
 return cat,variants[cycle%len(variants)],cycle//len(variants)+1


def photography_item(image,page,caption,category,provider,width=None,height=None,author='',metrics=None):
 if not public_url(image) or not public_url(page) or not domestic_source(page):return None
 if re.search(r'nude|naked|shirtless|underwear|lingerie|色情|裸|赤膊|内裤|内衣|泳装|泳裤|腹肌|肌肉|AI.generated|AI.image|AI生成|插画|动漫|cartoon|illustration|prompt|midjourney',caption+' '+page,re.I):return None
 if isinstance(width,(int,float)) and isinstance(height,(int,float)) and (min(width,height)<280 or not .45<=width/height<=1.9):return None
 host=(urlparse(page).hostname or '').removeprefix('www.')
 label=next((label for domain,label in [('pinterest.com','Pinterest'),('pexels.com','Pexels'),('unsplash.com','Unsplash'),('pixabay.com','Pixabay'),('flickr.com','Flickr'),('tuchong.com','图虫'),('duitang.com','堆糖'),('poco.cn','POCO'),('mipai.com.cn','米拍'),('zcool.com.cn','站酷'),('weibo.com','微博'),('xiaohongshu.com','小红书'),('douyin.com','抖音')] if host==domain or host.endswith('.'+domain)),host)
 uid=identity(image)
 return {'id':uid,'imageKey':uid,'image':image,'originalImage':image,'url':page,'source':label,'discoveryProvider':provider,
  'originalTitle':html.unescape(caption)[:1000],'title':category+' · 氛围摄影','channel':'photo','category':category,
  'tags':[],'author':author,'width':width or 800,'height':height or 1000,'engagement':metrics or {},
  'collectedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}


def parse_bing(text,category):
 rows={}
 for raw in re.findall(r'\bm="([^"]+)"',text):
  try:d=json.loads(html.unescape(raw))
  except (ValueError,TypeError):continue
  if not visual_filter.ready() and not MALE.search(str(d.get('t') or d.get('desc') or '')):continue
  item=photography_item(d.get('murl',''),d.get('purl',''),d.get('t') or d.get('desc') or '',category,'必应图片',d.get('ow'),d.get('oh'))
  if item:rows[item['id']]=item
 return list(rows.values())


SO_QUERIES={
 '电影人像':['男生 电影感 摄影','男士 氛围感 写真','男性 情绪 人像'],
 '黑白情绪':['男生 黑白 人像 摄影','男士 黑白 情绪 写真','男性 黑白 肖像'],
 **{cat:terms for cat,terms in DUITANG_QUERIES.items() if cat in TOPICS['photo']}}


def parse_so(data,category):
 if not isinstance(data.get('list'),list):raise ValueError('search unavailable')
 result=[]
 for row in data['list']:
  page=row.get('link','')
  if page.startswith('http://'):page='https://'+page[7:]
  try:w,h=int(row.get('width') or 0),int(row.get('height') or 0)
  except (TypeError,ValueError):continue
  caption=html.unescape(re.sub('<[^>]+>',' ',row.get('title') or ''))
  if not visual_filter.ready() and not MALE.search(caption):continue
  image=row.get('img') or ''
  item=photography_item(image,page,caption,category,'360图片',w,h)
  if item:
   item['imageDelivery']='搜索结果图片地址';result.append(item)
 return result


def so_photos(category,cursor):
 cats=list(SO_QUERIES) if category=='全部' else [category];cat=cats[cursor%len(cats)]
 cycle=cursor//len(cats);terms=SO_QUERIES[cat];query=terms[cycle%len(terms)];page=cycle//len(terms)
 def fetch():
  data=json.loads(read_public('https://image.so.com/j?'+urlencode({'q':'男生 摄影 '+query,'sn':page*30,'pn':30},quote_via=quote)))
  return screen_photography(parse_so(data,cat))
 return public_cached(('360-domestic-v6',cat,query,page),fetch)


class EditorialImages(HTMLParser):
 def __init__(self,text):
  super().__init__();self.depth=0;self.body_depth=None;self.images=[];self.feed(text)
 def handle_starttag(self,tag,attrs):
  a=dict(attrs)
  if tag=='div':
   self.depth+=1
   if 'article-body-content' in a.get('class','').split():self.body_depth=self.depth
  if tag=='img' and (self.body_depth is not None or a.get('data-fp-lead-image')=='true'):
   url=a.get('src','')
   if url.startswith('https://hips.hearstchina.com/hmg-prod/images/'):
    self.images.append(url.split('?')[0]+'?resize=980:*')
 def handle_endtag(self,tag):
  if tag=='div':
   if self.depth==self.body_depth:self.body_depth=None
   self.depth-=1


def ellemen_photos(category,cursor):
 def fetch():
  listing=read_public('https://www.ellemen.com/person/').decode('utf-8','replace')
  links=list(dict.fromkeys(re.findall(r'https://www\.ellemen\.com/person/a\d+/[^"<> \\]+/',listing)))
  if not links:raise ValueError('empty magazine listing')
  # Read complete public series. Once the current listing is exhausted, check it again for new articles.
  page=links[cursor%len(links)]
  text=read_public(page).decode('utf-8','replace')
  title=re.search(r'<title[^>]*>(.*?)</title>',text,re.S)
  caption=html.unescape(title.group(1)) if title else 'ELLEMEN 男性摄影'
  images=list(dict.fromkeys(EditorialImages(text).images))
  rows=[]
  for image in images[:60]:
   p=photography_item(image,page,caption,'电影人像','ELLEMEN公开作品')
   if p:
    p['source']='ELLEMEN 睿士';rows.append(p)
  return sum((screen_photography(rows[i:i+30]) for i in range(0,len(rows),30)),[])
 return public_cached(('ellemen-public',category,cursor),fetch)


def bing_photos(category,cursor):
 cats=list(SO_QUERIES) if category=='全部' else [category];cat=cats[cursor%len(cats)];cycle=cursor//len(cats);terms=SO_QUERIES[cat];query=terms[cycle%len(terms)];page=cycle//len(terms)+1
 def fetch():
  params=urlencode({'q':'男生 人像 写真 '+query+' (site:tuchong.com OR site:zcool.com.cn OR site:poco.cn OR site:mipai.com.cn)','first':(page-1)*35,'count':35,'mkt':'zh-CN','adlt':'strict'},quote_via=quote)
  text=read_public('https://www.bing.com/images/async?'+params).decode('utf-8','replace')
  candidates=parse_bing(text,cat)
  if not candidates and re.search(r'captcha|verify you|challenge',text,re.I):raise ValueError('search verification')
  return screen_photography(candidates)
 return public_cached(('bing-portrait-v7',cat,query,page),fetch)


def parse_flickr(text,category):
 marker='modelExport: '
 if marker not in text:raise ValueError('flickr search unavailable')
 data,_=json.JSONDecoder().raw_decode(text.split(marker,1)[1])
 rows=data['main']['search-photos-lite-models'][0]['data']['photos']['data']['_data']
 result=[]
 for wrapper in rows:
  if not isinstance(wrapper,dict):continue
  row=wrapper.get('data',{})
  if not isinstance(row,dict) or not row.get('isPublic'):continue
  sizes=row.get('sizes',{}).get('data',{})
  size=next((sizes[k]['data'] for k in ['l','c','z'] if k in sizes),{})
  image=size.get('displayUrl','')
  if image.startswith('//'):image='https:'+image
  if urlparse(image).hostname!='live.staticflickr.com':continue
  owner=str(row.get('ownerNsid',''));photo_id=str(row.get('id',''))
  if not re.fullmatch(r'[0-9]+@N[0-9]+',owner) or not photo_id.isdigit():continue
  caption=str(row.get('title') or '')+' '+re.sub('<[^>]+>',' ',str(row.get('description') or ''))
  item=photography_item(image,'https://www.flickr.com/photos/'+owner+'/'+photo_id+'/',caption,category,'Flickr',size.get('width'),size.get('height'),row.get('username',''),{'favorites':count_value(row,'faveCount')})
  if item:
   item['licenseCode']=row.get('license');result.append(item)
 return result


def flickr_photos(category,cursor):
 cat,query,page=photo_plan(category,cursor)
 def fetch():
  text=read_public('https://www.flickr.com/search/?'+urlencode({'text':'handsome male model '+query,'page':page,'sort':'relevance'})).decode('utf-8','replace')
  return screen_photography(parse_flickr(text,cat))
 return public_cached(('flickr-photo-v3',cat,query,page),fetch)


try:REJECTED_FINGERPRINTS=set(json.loads((Path(__file__).resolve().parent/'rejected-photo-fingerprints.json').read_text()))
except (OSError,ValueError):REJECTED_FINGERPRINTS=set()


def screen_photography(rows):
 # Run each actual image through the model; search titles alone cannot establish subject.
 candidates=list({p['id']:p for p in rows}.values())[:30]
 checks=list(VISUAL_POOL.map(lambda p:visual_filter.accept(p['image'],read_image),candidates))
 result=[]
 for p,ok in zip(candidates,checks):
  if not ok or not domestic_source(p.get('url','')):continue
  meta=dict(visual_filter.metadata(p['image']));fingerprint=meta.pop('fingerprint',None)
  if fingerprint in REJECTED_FINGERPRINTS:continue
  photo_id='photo-'+fingerprint if fingerprint else p['id']
  result.append({**p,**meta,'visualChecked':True,'reviewed':True,'reviewState':'automated-screened','aestheticVersion':REVIEW_POLICY,'screening':'adult-male-clothed-clip','screeningVersion':REVIEW_POLICY,'id':photo_id,'imageKey':photo_id,**({'fingerprint':fingerprint} if fingerprint else {})})
 return result


CATALOG_PATH=Path(os.environ.get('OOTD_CATALOG_PATH','/tmp/ootd-photo-catalog-v3.json'))
LIVE_CATALOG=OrderedDict()
ACTIVE_SEARCHES={}
try:
 for p in json.loads(CATALOG_PATH.read_text()):
  if p.get('visualChecked'):LIVE_CATALOG[p['id']]=p
except (OSError,ValueError,TypeError):pass


def approved_photo(p):
 if not (p.get('reviewed') and p.get('aestheticVersion')==REVIEW_POLICY and p.get('visualChecked')):return False
 url=p.get('url','')
 return domestic_source(url)


def catalog_rows(category):
 try:seed=json.loads((Path(__file__).resolve().parent/'photo-catalog.json').read_text())
 except (OSError,ValueError):seed=[]
 with LOCK:rows=list({p['id']:p for p in seed+list(LIVE_CATALOG.values()) if approved_photo(p)}.values())
 rows.sort(key=lambda p:str(p.get('collectedAt') or ''),reverse=True)
 return [p for p in rows if category=='全部' or p['category']==category]


def remember_photos(rows):
 if not rows:return
 with LOCK:
  for p in rows:
   if not approved_photo(p):p={**p,'reviewed':False,'reviewState':'pending','aestheticVersion':REVIEW_POLICY}
   LIVE_CATALOG[p['id']]=p
  while len(LIVE_CATALOG)>2000:LIVE_CATALOG.popitem(last=False)
  try:
   CATALOG_PATH.parent.mkdir(parents=True,exist_ok=True)
   temp=CATALOG_PATH.with_suffix('.tmp');temp.write_text(json.dumps(list(LIVE_CATALOG.values()),ensure_ascii=False));temp.replace(CATALOG_PATH)
  except OSError:pass


def seed_photos(category,cursor):return catalog_rows(category)[cursor*24:(cursor+1)*24]

def photographer_page(category,cursor,author):
 rows=[p for p in catalog_rows(category) if p.get('source')==author]
 more=(cursor+1)*24<len(rows)
 return {'items':rows[cursor*24:(cursor+1)*24],'nextCursor':cursor+1 if more else cursor,'hasMore':more,'sourceAvailable':True,'sources':[{'name':author,'available':True}],'catalogCount':len(rows)}


def discover(channel,category,cursor,exclude=None):
 if channel!='photo':raise ValueError('photography only')
 def collect(fn,args):
  rows,ok=fn(*args);remember_photos(rows);return rows,ok
 specs=[('ELLEMEN公开作品',ellemen_photos,(category,cursor)),('360 图片',so_photos,(category,cursor)),('摄影社区搜索',bing_photos,(category,cursor))]
 if category in TOPICS['photo'] or category=='全部':
  specs += [('堆糖',duitang,(j,cursor)) for j in plan('photo',category,cursor)]
  specs += [('图虫',tuchong,('photo',category,cursor))]
 if category=='全部':
  specs.insert(0,('图虫公开标签',tuchong_tag_photos,(cursor,)))
 tasks={}
 scheduled=True
 with LOCK:
  for name,fn,args in specs:
   key=(name,str(args))
   # Bound concurrent searches across clients, including refresh and repeated scroll.
   if key not in ACTIVE_SEARCHES and sum(not f.done() for f in ACTIVE_SEARCHES.values())<6:
    ACTIVE_SEARCHES[key]=POOL.submit(collect,fn,args)
   if key in ACTIVE_SEARCHES:tasks[ACTIVE_SEARCHES[key]]=name
   else:scheduled=False
  for key in list(ACTIVE_SEARCHES):
   if len(ACTIVE_SEARCHES)>96 and ACTIVE_SEARCHES[key].done():del ACTIVE_SEARCHES[key]
 catalog=catalog_rows(category)
 existing=([p for p in catalog if p['id'] not in exclude][:24] if exclude is not None else catalog[cursor*24:(cursor+1)*24])
 done,pending=cf.wait(tasks,timeout=.15 if existing else 28) if tasks else (set(),set())
 result={p['id']:p for p in existing};statuses={name:{'name':name,'available':False,'state':'fetching'} for name,_,_ in specs}
 for f in done:
  try:batch,ok=f.result()
  except Exception:batch,ok=[],False
  status=statuses[tasks[f]];status['available']|=ok;status['state']='ready' if status['available'] else 'unavailable'
  for p in batch:
   if approved_photo(p):result[p['id']]=p
 # Include newly completed catalog entries from other searches, in stable page order.
 if done:catalog=catalog_rows(category)
 if exclude is None:
  for p in catalog[cursor*24:(cursor+1)*24]:result[p['id']]=p
 rows=([p for p in catalog if p['id'] not in exclude][:24] if exclude is not None else list(result.values()))
 # The scroll feed must revisit a page if the worker limit prevented scheduling a source.
 next_cursor=cursor+1 if scheduled or exclude is None else cursor
 return {'items':rows,'nextCursor':next_cursor,'hasMore':bool(specs) or len(rows)==24,'sourceAvailable':True,'searchAvailable':any(s['available'] for s in statuses.values()),
  'sources':list(statuses.values()),'catalogCount':len(catalog),'photographerCount':len({p.get('sourceId') or p.get('source') for p in catalog}),
  'mode':'live','checkedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}

class Handler(BaseHTTPRequestHandler):
 def send(self,status,data):
  body=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_GET(self):
  if personal.handle(self,lambda:catalog_rows("全部")):return
  u=urlparse(self.path)
  if u.path=='/api/sources':
   registry=Path(__file__).resolve().parent/'photographer-sources.json'
   try:rows=json.loads(registry.read_text());rows=[r for r in rows if domestic_source(r.get('url',''))]
   except (OSError,ValueError):rows=[]
   return self.send(200,{'items':rows,'count':len(rows)})
  if u.path=='/api/health':
   try:source_count=len(json.loads((Path(__file__).resolve().parent/'photographer-sources.json').read_text()))
   except (OSError,ValueError):source_count=0
   return self.send(200,{'ok':True,'mode':'live','imageStorage':False,'privatePersonalStorage':True,'visualScreening':visual_filter.ready(),'version':'domestic-continuous-v7','reviewPolicy':REVIEW_POLICY,'providers':PROVIDERS,'photographerCount':source_count,'catalogCount':len(catalog_rows('全部'))})
  if u.path!='/api/discover':
   name='index.html' if u.path=='/' else u.path.lstrip('/')
   if name not in {'index.html','app.js','style.css','feed-utils.js','sw.js','personal.js'}:return self.send(404,{'error':'not_found'})
   body=(Path(__file__).resolve().parent/name).read_bytes();self.send_response(200);self.send_header('Content-Type',mimetypes.guess_type(name)[0] or 'application/octet-stream');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
  q=parse_qs(u.query);channel=q.get('channel',['photo'])[0];category=q.get('category',['全部'])[0]
  try:cursor=int(q.get('cursor',['0'])[0])
  except ValueError:return self.send(400,{'error':'invalid_cursor'})
  if channel!='photo' or category!='全部' and category not in PHOTO_QUERIES or not 0<=cursor<=100000:return self.send(400,{'error':'invalid_filter'})
  if not GATE.acquire(blocking=False):return self.send(429,{'error':'busy','retryAfter':3})
  try:
   author=q.get('source',['all'])[0]
   if author!='all':
    data=photographer_page(category,cursor,author)
   else:data=discover(channel,category,cursor)
   self.send(200 if data['sourceAvailable'] else 503,data)
  except (BrokenPipeError,ConnectionResetError):pass
  finally:GATE.release()
 def do_POST(self):
  if personal.handle(self,lambda:catalog_rows("全部")):return
  if urlparse(self.path).path!='/api/discover':return self.send(404,{'error':'not_found'})
  try:
   size=int(self.headers.get('Content-Length','0'))
   if not 0<size<=200000:return self.send(400,{'error':'invalid_body'})
   q=json.loads(self.rfile.read(size));cursor=q.get('cursor',0);category=q.get('category','全部');author=q.get('source','all');exclude=q.get('exclude',[])
   if q.get('channel','photo')!='photo' or not isinstance(cursor,int) or not 0<=cursor<=100000 or category!='全部' and category not in PHOTO_QUERIES or not isinstance(exclude,list) or len(exclude)>6500 or any(not isinstance(x,str) or len(x)>100 for x in exclude):return self.send(400,{'error':'invalid_filter'})
  except (ValueError,TypeError):return self.send(400,{'error':'invalid_body'})
  if not GATE.acquire(blocking=False):return self.send(429,{'error':'busy','retryAfter':3})
  try:
   if author=='all':data=discover('photo',category,cursor,set(exclude))
   else:
    rows=[p for p in catalog_rows(category) if p.get('source')==author and p['id'] not in set(exclude)]
    data={'items':rows[:24],'nextCursor':cursor+1,'hasMore':len(rows)>24,'sourceAvailable':True,'catalogCount':len(rows)}
   self.send(200,data)
  except (BrokenPipeError,ConnectionResetError):pass
  finally:GATE.release()
 def log_message(self,fmt,*args):print(fmt%args,flush=True)

if __name__=='__main__':
 personal.resume()
 ThreadingHTTPServer(('127.0.0.1',int(os.getenv('PORT','8794'))),Handler).serve_forever()
