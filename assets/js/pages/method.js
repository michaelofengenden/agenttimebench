(function(){function go(){var id=decodeURIComponent(location.hash.slice(1));if(!id)return;var el=document.getElementById(id);if(!el){if(/^(what-we-ask|durations|v1-1|combined-score|preliminary|measurement|endings|timing-error|within-\d+|grading|agents|glossary|paper-method)$/.test(id))location.replace(AT.href('v1-1/method/')+location.hash);return;}
var fold=el.closest('details');if(fold&&!fold.open){fold.open=true;fold.scrollIntoView();}}
addEventListener('hashchange',go);go();})();
