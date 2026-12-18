"use strict";
const form=document.getElementById("loginForm");
const errorBox=document.getElementById("loginError");
const button=document.getElementById("loginButton");
form.addEventListener("submit",async event=>{
  event.preventDefault(); errorBox.textContent=""; button.disabled=true; button.textContent="Проверка…";
  try{
    const response=await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({username:form.username.value.trim(),password:form.password.value})});
    const data=await response.json();
    if(!response.ok) throw new Error(data.detail||"Не удалось войти");
    form.password.value=""; location.assign("/admin");
  }catch(error){errorBox.textContent=error.message||"Ошибка входа";}
  finally{button.disabled=false;button.textContent="Войти";}
});
