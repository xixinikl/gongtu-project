(()=>{
  'use strict';
  const token=()=>localStorage.getItem('gontu_token')||'';
  const esc=value=>{const node=document.createElement('div');node.textContent=value??'';return node.innerHTML};
  const fmt=ms=>{const s=Math.round((ms||0)/1000);return s>=60?`${Math.floor(s/60)}分${s%60}秒`:`${s}秒`};

  async function init(){
    if(!token()){
      location.assign('/login.html?next='+encodeURIComponent(location.pathname));
      return;
    }
    try{
      const response=await fetch('/api/quantity/review-summary',{headers:{Authorization:'Bearer '+token()}});
      const data=await response.json();
      if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'复盘读取失败');

      document.getElementById('stats').innerHTML=`
        <div class="review-stat"><strong>${data.evidence_count}</strong><span>条真实训练证据</span></div>
        <div class="review-stat"><strong>${data.single_count}</strong><span>道单题诊断</span></div>
        <div class="review-stat"><strong>${data.set_count}</strong><span>套已交卷训练</span></div>`;

      const rec=data.recommendation;
      document.getElementById('recommendation').innerHTML=`
        <div class="q-eyebrow">下一步做什么</div>
        <h2>${esc(rec.topic)}专项</h2>
        <p class="q-muted">${esc(rec.reason)}</p>
        <a class="q-btn" href="/quantity-single.html?topic=${encodeURIComponent(rec.topic)}">现在开始下一题</a>`;

      document.getElementById('topics').innerHTML=data.topic_reviews.length
        ?data.topic_reviews.map(item=>{
          const confidence=item.needed_for_stable
            ?`当前 ${item.attempted}/5 题，仍需 ${item.needed_for_stable} 题再判断是否稳定`
            :'已达到 5 题基础证据，可继续观察趋势';
          return `<div class="q-row"><div>
            <strong>${esc(item.topic)} · ${Math.round(item.accuracy*100)}%</strong>
            <span>平均 ${item.average_seconds} 秒${item.top_stuck_step?'，常卡在'+esc(item.top_stuck_step):''}</span>
            <span class="q-evidence-note">${confidence}</span>
          </div><a class="q-btn secondary" href="/quantity-single.html?topic=${encodeURIComponent(item.topic)}">继续练</a></div>`;
        }).join('')
        :'<div class="q-empty">还没有单题记录。先做一道题，才能判断问题是否稳定。</div>';

      document.getElementById('timeline').innerHTML=data.timeline.length
        ?data.timeline.map(item=>`<article><strong>${esc(item.title)} · ${esc(item.result)}</strong><span>${fmt(item.elapsed_ms)} · ${new Date(item.updated_at).toLocaleString('zh-CN')}</span>${item.kind==='set'?`<a href="/quantity-practice.html?view=review&amp;session=${encodeURIComponent(item.id)}">打开逐题复盘</a>`:''}</article>`).join('')
        :'<div class="q-empty">完成训练后，这里会按时间显示记录。</div>';
      await loadRecommendations();
    }catch(error){
      const node=document.getElementById('error');
      node.textContent=error.message;
      node.hidden=false;
    }
  }
  const KIND={review:'错题复习',weakness:'薄弱题型',baseline:'建立基线',explore:'探索新题型'};
  async function loadRecommendations(){
    const response=await fetch('/api/quantity/recommendations?limit=5',{headers:{Authorization:'Bearer '+token()}});
    const data=await response.json();
    if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'推荐读取失败');
    document.getElementById('recIntro').textContent=data.cold_start
      ?'你还没有作答记录，先从考试价值高的题型各做一道，系统会根据结果调整推荐。'
      :`根据你的 ${data.evidence_count} 条作答记录生成：到期错题优先，其次是掌握度低的题型，再留一道探索题。`;
    document.getElementById('recItems').innerHTML=data.items.map((item,index)=>`
      <div class="q-row"><div>
        <strong>${index+1}. ${esc(item.topic)} · 第${item.set_no}套第${item.question_no}题 <span class="q-pill" style="display:inline-block;margin:0 0 0 6px">${esc(KIND[item.kind]||item.kind)}</span></strong>
        <span>${esc(item.reason)}</span>
        <span class="q-evidence-note">${esc(item.exam_decision_label||'')}${item.estimated_seconds?' · 建议 '+item.estimated_seconds+' 秒':''}</span>
      </div><a class="q-btn" href="/quantity-single.html?question=${encodeURIComponent(item.question_id)}">做这题</a></div>`).join('')
      ||'<div class="q-empty">暂时没有可推荐的题目。</div>';
    const shown=data.topic_mastery.filter(item=>item.attempts>0);
    document.getElementById('mastery').innerHTML=shown.length
      ?shown.map(item=>`<div class="q-row"><div>
          <strong>${esc(item.topic)} · ${Math.round(item.mastery*100)}% <span class="q-pill" style="display:inline-block;margin-left:6px">${esc(item.status)}</span></strong>
          <span>做过 ${item.attempts} 题，对 ${item.correct} 题${item.attempts<3?'；题还少，再做几题判断会更准':''}</span>
        </div></div>`).join('')
      :'<div class="q-empty">做几道题后，这里会显示每个题型的掌握度。</div>';
  }
  init();
})();
