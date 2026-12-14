&НаКлиенте
Перем Задание, Завершено;

&НаКлиенте
Процедура ПриОткрытии(Отказ)
    Задание = ВладелецФормы.ЗаданиеВыбораФайлаHTML();
    Если Задание = Неопределено Тогда Отказ = Истина; Возврат; КонецЕсли;
    Заголовок = "Testpilot File " + Задание.Токен + " (preparing)";
    Завершено = Ложь;
    PickerPage = "<html><head><title>Testpilot</title></head><body>
    |<input id='file' type='file' autofocus><div id='parts' hidden></div>
    |<script>(function(){
    |var input=document.getElementById('file'), parts=document.getElementById('parts');"
        + ВладелецФормы.СкриптХешаФайлаHTML() + "
    |input.addEventListener('change',function(){
    |var f=input.files[0], offset=0, sha=digest();
    |parts.textContent='';parts.removeAttribute('data-state');
    |if(input.files.length!==1||!f||f.size>52428800){parts.setAttribute('data-state','error');return;}
    |function read(){
    |if(input.files.length!==1||input.files[0]!==f)return;
    |if(offset>=f.size){parts.setAttribute('data-hash',sha.finish(f.size));parts.setAttribute('data-state','ready');return;}
    |var reader=new FileReader();reader.onerror=function(){parts.setAttribute('data-state','error');};
    |var end=Math.min(offset+524288,f.size);
    |reader.onload=function(){
    |  try{
    |    var bytes=new Uint8Array(reader.result);
    |    sha.add(bytes);
    |    if(input.hasAttribute('data-copy')){
    |      var s=document.createElement('span'), buffer='';
    |      for(var i=0;i<bytes.length;i+=16384)buffer+=String.fromCharCode.apply(null,bytes.subarray(i,i+16384));
    |      s.textContent=btoa(buffer);parts.appendChild(s);
    |    }
    |    offset=end;read();
    |  }catch(e){parts.setAttribute('data-state','error');}
    |};reader.readAsArrayBuffer(f.slice(offset,end));
    |}read();});
    |})();</script></body></html>";
    ТекущийЭлемент = Элементы.FileInput;
    ПодключитьОбработчикОжидания("КонтрольВыбранногоФайла", 1, Ложь);
КонецПроцедуры

&НаКлиенте
Процедура КонтрольВыбранногоФайла()
    Если Завершено Тогда Возврат; КонецЕсли;
    Если ТекущаяДата() >= Задание.Срок Или Не Задание.Право.Существует() Тогда
        ЗавершитьВыбор("html_file_dialog_timeout");
        Возврат;
    КонецЕсли;
    Попытка
        Документ = Элементы.FileInput.Документ;
        Если Документ = Неопределено Или Документ = Null Тогда Возврат; КонецЕсли;
        Узел = Документ.getElementById("file");
        Если Узел = Неопределено Или Узел = Null Тогда Возврат; КонецЕсли;
        Если Не Узел.hasAttribute("data-ready") Тогда
            Если Задание.Фильтр <> "" Тогда Узел.setAttribute("accept", Задание.Фильтр); КонецЕсли;
            Если Задание.ПереносБайтами Тогда Узел.setAttribute("data-copy", ""); КонецЕсли;
            Узел.focus();
            Если Документ.activeElement = Null Или Не Документ.activeElement.isSameNode(Узел) Тогда Возврат; КонецЕсли;
            Узел.setAttribute("data-ready", "true");
            Заголовок = "Testpilot File " + Задание.Токен;
        КонецЕсли;
        Части = Документ.getElementById("parts");
        Код = Части.getAttribute("data-state");
        Если Код = "error" Тогда ЗавершитьВыбор("html_file_unavailable"); Возврат; КонецЕсли;
        Если Код <> "ready" Тогда Возврат; КонецЕсли;
        Если Узел.files.length <> 1 Тогда ЗавершитьВыбор("html_file_content_mismatch"); Возврат; КонецЕсли;
        Файл = Узел.files.item(0);
        Если Файл.name <> Задание.Имя Или Файл.size <> Задание.Размер Тогда
            ЗавершитьВыбор("html_file_content_mismatch"); Возврат;
        КонецЕсли;
        Если Части.getAttribute("data-hash") <> Задание.Хеш Тогда
            ЗавершитьВыбор("html_file_content_mismatch"); Возврат;
        КонецЕсли;
        Закодировано = Новый Массив;
        Для Инд = 0 По Части.children.length - 1 Цикл
            Закодировано.Добавить(Строка(Части.children.item(Инд).textContent));
        КонецЦикла;
        Завершено = Истина;
        ВладелецФормы.ПодтвердитьВыборФайлаHTML(Задание.Токен, Узел.files, Закодировано,
            Строка(Файл.type), Файл.lastModified);
        Закрыть();
    Исключение
        ЗавершитьВыбор("html_file_unavailable");
    КонецПопытки;
КонецПроцедуры

&НаКлиенте
Процедура ЗавершитьВыбор(Код)
    Завершено = Истина;
    ВладелецФормы.ПрерватьВыборФайлаHTML(Задание.Токен, Код);
    Закрыть();
КонецПроцедуры

&НаКлиенте
Процедура ПриЗакрытии(ЗавершениеРаботы)
    Если Не Завершено И Задание <> Неопределено Тогда
        ВладелецФормы.ПрерватьВыборФайлаHTML(Задание.Токен, "html_file_selection_cancelled");
    КонецЕсли;
КонецПроцедуры
