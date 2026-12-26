'use strict';
'require view';
'require rpc';
'require mu300.common as M';

var callGet = rpc.declare({ object: 'bixi-wifi', method: 'get', nobatch: true, expect: { '': {} } });
var callSet = rpc.declare({ object: 'bixi-wifi', method: 'set', nobatch: true, params: ['enabled', 'ssid', 'password', 'band', 'standard', 'security', 'hidden', 'country'], expect: { '': {} } });

return view.extend({
	load: function() { return L.resolveDefault(callGet(), {}); },
	render: function(cfg) {
		M.injectCss();
		M.localizeMenu();
		var root = document.createElement('div');
		root.className = 'mud';
		root.innerHTML = `
<style>
.bw-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.bw-field{display:flex;flex-direction:column;gap:6px;margin:10px 0}
.bw-field label{font-size:.82rem;color:var(--text-muted,var(--text-light,#888))}
.bw-field input,.bw-field select{width:100%;box-sizing:border-box;min-height:38px;border:1px solid var(--hairline,var(--border,#444));border-radius:var(--radius-base,.5rem);padding:6px 10px;background:var(--surface,var(--background,#18181c));color:var(--text,#eee)}
.bw-pw{display:flex;gap:8px;align-items:center}.bw-pw input{flex:1}
.bw-toggle{display:flex;align-items:center;gap:9px;font-size:.86rem;margin:10px 0;cursor:pointer}
.bw-actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}
@media(max-width:720px){.bw-grid{grid-template-columns:1fr}}
</style>
<section class="mud-card">
 <div style="display:flex;align-items:center;justify-content:space-between;gap:10px">
  <h3 style="margin:0">Wi-Fi 7 无线热点（MIX Flip 2）</h3>
  <button class="mud-btn" id="bw-refresh" type="button">刷新</button>
 </div>
 <div class="mud-r"><span class="mud-k">当前状态</span><span class="mud-v" id="bw-state">--</span></div>
 <div class="mud-r"><span class="mud-k">信道与频宽</span><span class="mud-v" id="bw-chan">--</span></div>
 <div class="mud-r"><span class="mud-k">已连客户端</span><span class="mud-v" id="bw-clients">--</span></div>
 <div class="bw-grid" style="margin-top:12px">
  <div>
   <label class="bw-toggle"><input type="checkbox" id="bw-enabled"> 启用无线热点</label>
   <div class="bw-field"><label for="bw-ssid">热点名称 (SSID)</label><input id="bw-ssid" maxlength="32" autocomplete="off"></div>
   <div class="bw-field"><label for="bw-pass">热点密码（留空保持当前密码）</label>
    <div class="bw-pw"><input id="bw-pass" type="password" maxlength="63" placeholder="留空保持不变" autocomplete="new-password"><button class="mud-btn" id="bw-eye" type="button">显示</button></div>
   </div>
   <label class="bw-toggle"><input type="checkbox" id="bw-hidden"> 隐藏网络名称 (不广播 SSID)</label>
  </div>
  <div>
   <div class="bw-field"><label for="bw-band">频段</label><select id="bw-band"><option value="a">5 GHz（推荐，千兆兼顾稳定）</option><option value="bg">2.4 GHz（穿墙兼容）</option><option value="6ghz">6 GHz（需 WPA3 且地区支持）</option></select></div>
   <div class="bw-field"><label for="bw-std">Wi-Fi 标准</label><select id="bw-std"><option value="7">Wi-Fi 7 (802.11be)</option><option value="6">Wi-Fi 6 (802.11ax)</option><option value="5">Wi-Fi 5 (802.11ac)</option></select></div>
   <div class="bw-field"><label for="bw-sec">加密方式</label><select id="bw-sec"><option value="wpa2">WPA2-PSK（Wi-Fi 7 推荐）</option><option value="wpa3">WPA3-SAE</option><option value="open">开放无密码</option></select></div>
   <div class="bw-field"><label for="bw-country">国家 / 地区码</label><select id="bw-country"><option value="">保持当前</option><option value="CN">CN（中国）</option><option value="JP">JP（日本 · 解锁 6 GHz）</option><option value="US">US（美国 · 解锁 6 GHz）</option><option value="HK">HK（香港）</option><option value="TW">TW（台湾）</option><option value="SG">SG（新加坡）</option><option value="GB">GB（英国）</option><option value="DE">DE（德国）</option></select></div>
  </div>
 </div>
 <div class="bw-actions"><button class="mud-btn primary" id="bw-apply" type="button">保存并应用</button></div>
 <div class="mud-note" id="bw-msg" style="margin-top:10px" role="status">与手机系统「设置 → 热点」共用同一底层驱动（bixi-hotspot-ctl），修改会短暂断开热点重连。</div>
</section>`;
		var q = function(id) { return root.querySelector('#bw-' + id); };
		var busy = false;
		var paint = function(c) {
			c = c || {};
			q('state').textContent = c.active ? '运行中' : '已关闭';
			var bLabel = c.band === '6ghz' ? '6 GHz' : c.band === 'bg' ? '2.4 GHz' : '5 GHz';
			q('chan').textContent = (c.channel ? ('信道 ' + c.channel) : '--') + ' · ' + bLabel + (c.standard ? (' · Wi-Fi ' + c.standard) : '') + (c.country ? (' · ' + c.country) : '');
			q('clients').textContent = c.clients_count != null ? (c.clients_count + ' 台') : '--';
			q('enabled').checked = !!c.active;
			if (c.ssid) q('ssid').value = c.ssid;
			q('band').value = (c.band === 'bg' || c.band === '6ghz') ? c.band : 'a';
			q('std').value = (c.standard === '5' || c.standard === '6') ? c.standard : '7';
			q('sec').value = (c.security === 'wpa3' || c.security === 'open') ? c.security : 'wpa2';
			q('hidden').checked = !!c.hidden;
			if (c.country && q('country').querySelector('option[value="' + c.country + '"]')) q('country').value = c.country;
			q('pass').value = '';
			q('pass').placeholder = c.has_password ? '留空保持当前密码' : '请输入 8-63 位密码';
		};
		q('band').onchange = function() {
			if (q('band').value === '6ghz') q('sec').value = 'wpa3';
		};
		q('eye').onclick = function() {
			var p = q('pass');
			p.type = p.type === 'password' ? 'text' : 'password';
			q('eye').textContent = p.type === 'password' ? '显示' : '隐藏';
		};
		q('refresh').onclick = function() {
			if (busy) return;
			busy = true; q('msg').textContent = '正在读取当前热点配置…';
			callGet().then(function(r) {
				paint(r); q('msg').textContent = r && r.ok ? '已刷新。' : ('读取失败：' + (r && r.error || '未知错误'));
			}).catch(function(e) {
				q('msg').textContent = '读取失败：' + e.message;
			}).finally(function() { busy = false; });
		};
		q('apply').onclick = function() {
			if (busy) return;
			busy = true; q('apply').disabled = true; q('msg').textContent = '正在应用配置，热点将短暂重启…';
			callSet(
				q('enabled').checked ? '1' : '0',
				q('ssid').value.trim(),
				q('pass').value,
				q('band').value,
				q('std').value,
				q('sec').value,
				q('hidden').checked ? '1' : '0',
				q('country').value
			).then(function(r) {
				if (r && r.ok) {
					paint(r.config || {});
					q('msg').textContent = '已应用并生效！';
					M.toast('Wi-Fi 热点配置已生效', 'success');
				} else {
					var err = (r && r.error) || '应用失败';
					q('msg').textContent = '失败：' + err;
					M.toast(err, 'error');
				}
			}).catch(function(e) {
				q('msg').textContent = '请求超时或连接中断（若你正连着热点，请重新连回后刷新）：' + e.message;
			}).finally(function() { busy = false; q('apply').disabled = false; });
		};
		paint(cfg);
		return root;
	},
	handleSaveApply: null, handleSave: null, handleReset: null
});
