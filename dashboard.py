from contextlib import closing

import streamlit as st
from html import escape
import plotly.graph_objects as go

from prime.config import load_settings
from prime.project_state import (connect, init_db, recent_runs, list_business_dates,
                                 get_business_report, list_factor_dates, get_factor_analysis)

BLUE, PINK, INK, PALE = '#005BFF', '#F1117E', '#001A34', '#E5EFFF'
METRICS = [
    ('revenue', 'Выручка', 2, 1, ' ₽'),
    ('average_active', 'Активная база', 0, 1, ''),
    ('churn_rate', 'Отток подписок', 2, 100, '%'),
    ('average_payment', 'Средний платёж', 2, 1, ' ₽'),
    ('payment_frequency', 'Платежи на подписку', 4, 1, ''),
    ('failure_rate', 'Неуспешные платежи', 2, 100, '%'),
    ('sessions_per_100', 'Сессии на 100 подписок в сутки', 2, 1, ''),
]


def fmt(value, digits=2, suffix=''):
    return 'Нет данных' if value is None else f'{float(value):,.{digits}f}'.replace(',', ' ').replace('.', ',') + suffix


def money(value):
    if value is None:
        return 'Нет данных'
    return fmt(value, 0 if float(value).is_integer() else 2, ' ₽')


def style(fig, height=320):
    fig.update_layout(height=height, paper_bgcolor='white', plot_bgcolor='white',
                      font=dict(family='Arial, sans-serif', color=INK, size=13),
                      margin=dict(l=15, r=20, t=30, b=25), showlegend=False,
                      separators=', ', hoverlabel=dict(bgcolor='white', font_color=INK))
    fig.update_yaxes(gridcolor='#E8EDF5', zerolinecolor='#B8C6D9', automargin=True)
    fig.update_xaxes(showgrid=False, automargin=True)
    return fig


def comparison_chart(a, b, digits, scale, unit):
    values = [None if v is None else v * scale for v in (a, b)]
    fig = go.Figure(go.Bar(x=['Предыдущий', 'Текущий'], y=values,
                           marker_color=['#A9C7FF', BLUE], width=.48,
                           text=[fmt(v, digits, unit) if v is not None else '' for v in values],
                           textposition='outside', cliponaxis=False,
                           hovertemplate='%{x}: %{text}<extra></extra>'))
    fig.update_yaxes(rangemode='tozero', ticksuffix=unit)
    return style(fig, 245)


def waterfall(result):
    values = [float(result[k]) for k in ('base_effect', 'frequency_effect', 'price_effect', 'total_change')]
    fig = go.Figure(go.Waterfall(x=['Активная база', 'Частота платежей', 'Средний платёж', 'Итого'],
        measure=['relative', 'relative', 'relative', 'total'], y=values[:3]+[0],
        text=[('+' if v>0 else '')+fmt(v, 2, ' ₽') for v in values], textposition='outside',
        increasing={'marker': {'color': BLUE}}, decreasing={'marker': {'color': PINK}},
        totals={'marker': {'color': INK}}, connector={'line': {'color': '#A9B9CC', 'dash': 'dot'}},
        customdata=[fmt(v, 2, ' ₽') for v in values], hovertemplate='%{x}: %{customdata}<extra></extra>'))
    fig.update_yaxes(title='Изменение выручки, ₽', tickformat=',.0f'); fig.update_xaxes(tickangle=0); fig.update_traces(width=.45)
    return style(fig, 410)


def factor_section(result, chart_key="factor_business"):
    st.subheader('Что изменило выручку')
    if not result or result.get('status') != 'ok':
        st.info((result or {}).get('reason') or 'Нет сохранённого факторного расчёта.')
        return
    st.caption(f"{result['previous_start']} — {result['previous_end']} / {result['current_start']} — {result['current_end']} · {result.get('source', 'Источник не указан')}")
    cols = st.columns(3)
    for col, label, key in zip(cols, ['Предыдущая выручка', 'Текущая выручка', 'Изменение'], ['previous_revenue','current_revenue','total_change']):
        col.metric(label, money(result[key]), border=True)
    st.plotly_chart(waterfall(result), use_container_width=True, key=chart_key)
    effects = {label: float(result[key]) for label,key in [('Активная база','base_effect'),('Частота платежей','frequency_effect'),('Средний платёж','price_effect')]}
    main = max(effects, key=lambda k: abs(effects[k]))
    st.markdown(f"**Основной фактор изменения выручки: {main.lower()}.** Вклад составил {fmt(effects[main], 2, ' ₽')}.")
    negative = -sum(min(v,0) for v in effects.values())
    positive = sum(max(v,0) for v in effects.values())
    if negative and positive:
        st.write(f'Положительные эффекты компенсировали {fmt(positive/negative*100, 1, "%")} отрицательных эффектов.')
    st.caption('Метод цепных подстановок. Остаток сверки: '+fmt(round(sum(effects.values())-float(result['total_change']),2)+0.0,2,' ₽'))
    with st.expander('Исходные значения факторов'):
        st.dataframe([{'Фактор': label, 'Предыдущий': fmt(result['previous'][key], digits), 'Текущий': fmt(result['current'][key], digits)} for key,label,digits in [('average_active','Активная база',2),('successful_payments','Успешные платежи',0),('payment_frequency','Частота',6),('average_payment','Средний платёж, ₽',2)]], hide_index=True)


def business():
    dates = list_business_dates()
    if not dates:
        st.info('Нет сохранённых бизнес-отчётов.')
        return
    left,right = st.columns(2)
    selected = left.selectbox('Дата отчёта', dates)
    period = right.radio('Период', ['week','day'], format_func=lambda x: 'Неделя' if x=='week' else 'День', horizontal=True)
    report = get_business_report(selected)
    prev,cur = (report['comparisons'][period][k] for k in ('previous','current'))
    st.caption(f"{prev['period_start']} — {prev['period_end']} / {cur['period_start']} — {cur['period_end']} · {report.get('source','Источник не указан')}")
    if report.get('source') != 'live_postgresql':
        st.warning('Отчёт не получен из live PostgreSQL.')
    st.markdown('### Состояние бизнеса')
    for group in (METRICS[:3], METRICS[3:]):
        cols = st.columns(len(group))
        for col, (key,label,digits,scale,unit) in zip(cols,group):
            a,b = prev['metrics'].get(key),cur['metrics'].get(key)
            delta = None if a is None or b is None else ((b-a)*100 if scale==100 else ((b/a-1)*100 if a else None))
            change = 'Нет сравнения' if delta is None else ('+' if delta>0 else '')+fmt(delta,2,' п.п.' if scale==100 else '%')
            bad = delta is not None and (delta>0 if key in ('churn_rate','failure_rate') else delta<0)
            value = money(b) if key=='revenue' else fmt(b/1000,1,' тыс.') if key=='average_active' and b is not None else fmt(None if b is None else b*scale,digits,unit)
            col.markdown(f'<div class="prime-kpi"><div class="prime-label">{escape(label)}</div><div class="prime-value">{escape(value)}</div><div style="color:{PINK if bad else BLUE}">{escape(change)}</div></div>',unsafe_allow_html=True)
    st.subheader('Отток подписок')
    a,b = prev['metrics'].get('churn_rate'),cur['metrics'].get('churn_rate')
    if a is not None and b is not None:
        fig=go.Figure(go.Bar(y=['Предыдущий период','Текущий период'],x=[a*100,b*100],orientation='h',marker_color=['#A9C7FF',PINK if b>a else BLUE],text=[fmt(a*100,2,'%'),fmt(b*100,2,'%')],textposition='outside',cliponaxis=False))
        fig.update_xaxes(range=[0,max(a,b)*125 or 1],ticksuffix='%')
        st.plotly_chart(style(fig,220),use_container_width=True,key='churn_compare')
        st.write(f"Отток {'вырос' if b>a else 'снизился' if b<a else 'не изменился'}: {fmt(a*100,2,'%')} → {fmt(b*100,2,'%')}." )
    with st.expander('Подробное сравнение всех показателей'):
        st.dataframe([{'Показатель':label,'Предыдущий':fmt(None if prev['metrics'].get(key) is None else prev['metrics'][key]*scale,digits,unit),'Текущий':fmt(None if cur['metrics'].get(key) is None else cur['metrics'][key]*scale,digits,unit)} for key,label,digits,scale,unit in METRICS],hide_index=True,use_container_width=True)
    for section in (prev,cur):
        details=section.get('churn_details')
        if details: st.caption(f"{section['period_start']}: завершилось {details['churned']:,} из {details['active_start']:,} подписок начальной когорты.".replace(',',' '))
        for key in ('usage_reason','churn_reason'):
            if section.get(key): st.caption(section[key])
        if not all(section['quality'].get(k) for k in ('payments_ok','subscriptions_ok')):
            with st.expander('Ограничения качества: '+section['period_start']): st.json(section['quality'])
    for message in report.get('unavailable_metrics',{}).values(): st.caption(message)
    factor_section(report.get('factor_analysis'))
    st.subheader('Средний платёж и инфляция')
    inf=report.get('inflation',{})
    st.write(inf.get('message','Нет данных'))
    if inf.get('status')=='ok':
        cols=st.columns(3)
        for col,key,label in zip(cols,['payment_growth_pct','inflation_pct','real_growth_pct'],['Рост платежа','Инфляция','Реальный рост']): col.metric(label,fmt(inf.get(key),2,'%'),border=True)
    st.subheader('История показателей')
    if len(dates)<2:
        st.info('Для графика динамики нужны минимум два сохранённых отчёта.')
    else:
        key=st.selectbox('Показатель', [m[0] for m in METRICS],format_func=lambda k:next(m[1] for m in METRICS if m[0]==k))
        _,label,digits,scale,unit=next(m for m in METRICS if m[0]==key)
        history=[]
        for d in sorted(dates):
            r=get_business_report(d)
            if r.get('source')!=report.get('source'): continue
            v=r['comparisons'][period]['current']['metrics'].get(key)
            history.append((d,None if v is None else v*scale))
        fig=go.Figure(go.Scatter(x=[x[0] for x in history],y=[x[1] for x in history],mode='lines+markers',line={'color':BLUE,'width':3},connectgaps=False))
        fig.update_yaxes(ticksuffix=unit)
        if key == 'revenue':
            fig.update_yaxes(tickformat=',.0f')
            fig.update_traces(customdata=[fmt(v, 2, ' ₽') for _, v in history], hovertemplate='%{x}: %{customdata}<extra></extra>')
        st.plotly_chart(style(fig),use_container_width=True)
        st.caption('Только сохранённые отчёты того же источника; пропуски не заполняются.')


def technical(settings):
    a,b=st.columns(2)
    start=a.date_input('Начало replay',settings.replay_start)
    end=b.date_input('Конец replay',settings.replay_end)
    if start>end:
        st.error('Дата начала не может быть позже окончания'); return
    with closing(connect()) as conn:
        processed=conn.execute('SELECT COUNT(*) FROM processed_days WHERE report_date BETWEEN ? AND ?', (start.isoformat(),end.isoformat())).fetchone()[0]
        statuses=dict(conn.execute('SELECT status, COUNT(*) FROM runs GROUP BY status').fetchall())
    total=(end-start).days+1
    cols=st.columns(4)
    for col,label,value in zip(cols,['Обработано дней','Осталось дней','Успешные запуски','Ошибки'],[processed,total-processed,statuses.get('success',0),statuses.get('failed',0)]): col.metric(label,value,border=True)
    st.progress(processed/total,text=f'Replay: {processed} из {total} дней')
    st.caption('Статусы запусков за всю историю.')
    runs=recent_runs(st.selectbox('Количество записей',[20,50,100]))
    st.subheader('История запусков')
    if runs: st.dataframe(runs,hide_index=True)
    else: st.info('Запусков пока нет')
    errors=[r for r in runs if r['status']=='failed']
    st.subheader('Ошибки')
    if errors: st.dataframe(errors,hide_index=True)
    else: st.info('В выбранных запусках ошибок нет')
    st.button('Обновить данные')


def main():
    st.set_page_config(page_title='ПРАЙМ | Бизнес-мониторинг',layout='wide')
    st.markdown('''<style>.block-container{max-width:1450px;padding-top:2rem} [data-testid="stMetric"]{background:white;border-radius:16px;padding:16px} [data-testid="stMetricValue"]{font-weight:700}  .prime-kpi{background:white;border-radius:16px;padding:18px;min-height:132px;margin-bottom:12px;box-sizing:border-box} .prime-label{font-size:14px;min-height:42px;color:#52677C} .prime-value{font-size:clamp(19px,2vw,30px);font-weight:750;color:#001A34;white-space:normal;overflow-wrap:anywhere} @media print{.prime-kpi{break-inside:avoid}.block-container{max-width:100%;padding:0}} h1,h2,h3{letter-spacing:-.035em} [data-testid="stPlotlyChart"]{background:white;border-radius:16px;padding:8px}</style>''',unsafe_allow_html=True)
    st.title('ПРАЙМ / Бизнес-мониторинг')
    st.caption('Аналитика подписочного бизнеса')
    try: settings=load_settings()
    except ValueError as exc: st.error(str(exc)); return
    init_db()
    tabs=st.tabs(['Бизнес-аналитика','Факторный анализ','Технический мониторинг'])
    with tabs[0]: business()
    with tabs[1]:
        dates=list_factor_dates()
        if dates: factor_section(get_factor_analysis(st.selectbox('Дата факторного анализа',dates)), "factor_separate")
        else: st.info('Нет сохранённых расчётов.')
    with tabs[2]: technical(settings)


if __name__=='__main__': main()
